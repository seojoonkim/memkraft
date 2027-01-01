"""Singleton BM25 corpus index cache (v2.7.5).

The legacy ``MemKraft.search()`` method recomputed per-document term
frequencies, document lengths, and global document frequency on every
call.  For a 1k-doc corpus that's hundreds of file reads + tokenizations
per query — the dominant cost in the WS-A benchmarks.

This module caches the entire BM25 index (DF, TF, doc lengths) keyed
by a fingerprint over ``(path, mtime_ns, size)`` of every markdown
file in the corpus.  When any file is added, removed, or modified the
fingerprint changes and the index is rebuilt; otherwise repeated
searches reuse the cached index instantly.

Internal only.  Public ``MemKraft.search()`` and ``search_v2`` /
``search_smart`` benefit transparently.

Configuration
-------------
* ``MEMKRAFT_CORPUS_INDEX_DISABLE=1`` — disable the cache and rebuild
  on every call (regression-test escape hatch).

Thread safety
-------------
Singleton with a module-level lock around build + read.  The cached
:class:`CorpusIndex` is treated as read-only by callers; mutating any
of its dict / list fields is undefined behaviour and would corrupt
subsequent search calls.
"""

from __future__ import annotations
import typing

import hashlib
import logging
import marshal
import os
import threading
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Set

log = logging.getLogger("memkraft._corpus_index")

_ENV_DISABLE = "MEMKRAFT_CORPUS_INDEX_DISABLE"


def _disabled() -> bool:
    raw = os.environ.get(_ENV_DISABLE, "")
    return raw.strip() not in ("", "0", "false", "False", "FALSE")


@dataclass
class CorpusIndex:
    """Cached BM25 corpus statistics.

    Attributes are conceptually read-only; mutation is undefined.
    """

    doc_count: int
    avg_doc_len: float
    token_doc_freq: Dict[str, int] = field(default_factory=dict)
    doc_token_freqs: Dict[Path, Dict[str, int]] = field(default_factory=dict)
    doc_lengths: Dict[Path, int] = field(default_factory=dict)
    fingerprint: bytes = b""
    # v2.8.1: cheap identity hash (paths only, no stat) so the fast
    # path can verify it's looking at the right corpus when multiple
    # MemKraft instances share the singleton (e.g. across test runs).
    path_set_hash: bytes = b""
    # v2.8.3: per-doc (mtime_ns, size) so the search prefilter can
    # detect raw-write bypass (writes that didn't go through MemKraft
    # invalidate hooks) and refuse to skip a stale doc.
    doc_stat: Dict[Path, tuple] = field(default_factory=dict)
    # v2.8.4: cached ordered file list — callers (notably
    # ``MemKraft.search``) used to invoke ``self._all_md_files()`` a
    # second time after building the index, which on a 1k-doc corpus
    # repeats the entire directory scan + stat dance.  We now snapshot
    # the list at build time (deterministic order, same as
    # ``_compute_fingerprint``) so search loops can reuse it.
    file_list: list = field(default_factory=list)
    # v2.9 — inverted posting list (P3 in v2.9.0; compressed in v2.9.1).
    # ``content_postings[token]`` → list of **doc_ids** (ints) whose
    # body has that token (built from ``doc_token_freqs`` — same
    # source, just transposed).  ``filename_postings[token]`` → list
    # of **doc_ids** whose filename (stem, hyphens→spaces, lowered)
    # contains that token.  Together they let ``search()`` skip the
    # per-doc prefilter scan and iterate only candidate docs.
    #
    # v2.9.1 (P2): postings store int doc_ids instead of ``Path``
    # objects to cut memory ~40-60% on large corpora (Path objects
    # are ~200-300 bytes each; small ints share interned slots).
    # ``doc_id_map[doc_id] -> Path`` reverses the index when search
    # needs the actual path.  Public API unchanged — callers fetch
    # Paths via ``doc_id_map`` indexing.
    #
    # Filename substring matches (query in filename_lower) still need
    # the brute filename scan because token lookup misses
    # substrings of long filenames; the per-doc cost is one
    # ``str.__contains__`` though, much cheaper than the prefilter.
    content_postings: Dict[str, list] = field(default_factory=dict)
    filename_postings: Dict[str, list] = field(default_factory=dict)
    # v2.9.1 — doc_id <-> Path mapping.  ``doc_id_map[i]`` is the
    # Path corresponding to doc_id ``i``.  Stable for the lifetime of
    # this index instance (rebuilt on every corpus change anyway).
    doc_id_map: list = field(default_factory=list)
    # Reverse map kept for the rare callers that have a Path and want
    # to know its doc_id.  Currently unused by core but exposed for
    # forward compatibility (e.g. future per-doc score caching).
    doc_to_id: Dict[Path, int] = field(default_factory=dict)
    # v2.9: cached per-doc filename_lower string (stem with hyphens →
    # spaces, lowered) so the search hot path can do filename
    # substring matching without recomputing per doc.
    filename_lower: Dict[Path, str] = field(default_factory=dict)
    # v2.9.0 — Bloom filter (P1, exact set; "bloom" by convention only).
    # ``token_bloom`` is the union of every token that appears in any
    # document's content OR in any filename_lower tokenization.  When
    # NO query token is in ``token_bloom``, the only remaining way a
    # doc can match is via filename-substring (query_lower in
    # filename_lower).  ``filename_corpus`` is the concatenation of
    # every filename_lower string (joined with ``\x00`` so substring
    # matches can't cross file boundaries) — so we can answer
    # "is ``query_lower`` a substring of any filename?" in one
    # ``str.__contains__`` call instead of an O(N) per-doc scan.
    # Together they let ``search()`` early-exit on true no-match queries
    # before doing any candidate selection / alias expansion bookkeeping.
    token_bloom: set = field(default_factory=set)
    filename_corpus: str = ""
    # Documents updated in memory since the on-disk token cache was written.
    unsaved_docs: int = 0


# ── Module-level singleton ────────────────────────────────────────
_INDEX_CACHE: Optional[CorpusIndex] = None
_INDEX_LOCK = threading.Lock()
# One host process can serve several corpora (the Hermes gateway runs every
# profile).  With a single slot, each switch between corpora threw the index
# away and rebuilt it.  Indexes of inactive corpora are parked here by
# ``corpus_key`` and swapped back in; the fingerprint check still decides
# whether a parked index is current.
_KEYED_LOCK = threading.RLock()
_ACTIVE_KEY: str = ""
_SLOTS: Dict[str, "CorpusIndex"] = {}
_MAX_SLOTS = 8
_SLOT_SWAPS = 0
_BUILD_HITS = 0
_BUILD_MISSES = 0
# v2.8.1: write-path generation counter.  When a write path (track,
# update, fact_add, …) mutates a markdown file it bumps this counter
# via :func:`invalidate`.  ``get_corpus_index`` records the generation
# observed at build time and short-circuits the per-file ``stat()``
# fingerprint when the generation is unchanged.  This is the fast path
# for read-heavy workloads (search >> write).
_WRITE_GENERATION: int = 0
_INDEX_GENERATION: int = -1  # generation captured when _INDEX_CACHE was built
_FAST_HITS = 0
_PENDING_INVALIDATIONS: Set[Path] = set()
# 4.2.2: optional stat-scan TTL for trusted callers.  A long-lived host whose
# writes all go through ``invalidate()`` (e.g. the Hermes provider) can skip
# the per-search stat scan for ``_STAT_TTL`` seconds after a verified scan of
# the same corpus.  Writes from *other* processes become visible once the TTL
# expires.  Default 0 keeps the library exact.
_STAT_TTL: float = 0.0
_VERIFIED_AT: float = 0.0
_VERIFIED_KEY: str = ""
_TTL_HITS = 0
_INCREMENTAL_UPDATES = 0
# In-memory updates skip the on-disk token cache (reading and writing it costs
# seconds of CPU on a 44k-file store).  Once this many documents changed, one
# full pass rewrites it so a restarted process does not re-read too much.
_MAX_UNSAVED_DOCS = 500


def _compute_fingerprint(files: Iterable[Path]) -> tuple[bytes, list[tuple[Path, dict]]]:
    """Return (fingerprint, [(path, stat_tuple)…]) for the given files.

    Files that no longer exist (race with deletion) are silently
    skipped from both fingerprint and the returned list.  ``stat_tuple``
    is the (mtime_ns, size) pair — we keep it so the build phase can
    short-circuit on a stat we already did.
    """
    items: list[tuple[Path, dict]] = []
    h = hashlib.blake2b(digest_size=16)
    # Sort for determinism — fingerprint must not depend on directory
    # iteration order.
    for p in sorted(files, key=lambda x: str(x)):
        try:
            st = p.stat()
        except (FileNotFoundError, OSError):
            continue
        items.append((p, {"mtime_ns": st.st_mtime_ns, "size": st.st_size}))
        h.update(str(p).encode("utf-8", "replace"))
        h.update(b"\x00")
        h.update(int(st.st_mtime_ns).to_bytes(8, "little", signed=False))
        h.update(int(st.st_size).to_bytes(8, "little", signed=False))
        h.update(b"\xff")
    return h.digest(), items


def _fingerprint_from_snapshot(snapshot) -> tuple[bytes, bytes]:
    """Return ``(fingerprint, path_set_hash)`` from a stat snapshot.

    ``snapshot`` is the sorted ``[(path_str, mtime_ns, size), ...]`` list
    produced by :func:`memkraft._core_lifecycle_helpers.md_stat_snapshot`.
    Byte-for-byte identical to :func:`_compute_fingerprint` /
    :func:`_compute_path_set_hash` over the same files, but needs no
    ``Path`` objects and no extra ``stat`` calls.
    """
    h = hashlib.blake2b(digest_size=16)
    ph = hashlib.blake2b(digest_size=16)
    for path_str, mtime_ns, size in snapshot:
        encoded = path_str.encode("utf-8", "replace")
        h.update(encoded)
        h.update(b"\x00")
        h.update(int(mtime_ns).to_bytes(8, "little", signed=False))
        h.update(int(size).to_bytes(8, "little", signed=False))
        h.update(b"\xff")
        ph.update(encoded)
        ph.update(b"\x00")
    return h.digest(), ph.digest()


def _items_from_snapshot(snapshot) -> list:
    return [
        (Path(path_str), {"mtime_ns": mtime_ns, "size": size})
        for path_str, mtime_ns, size in snapshot
    ]


def _compute_path_set_hash(files: Iterable[Path]) -> bytes:
    """v2.8.1: cheap path-set identity (no ``stat``).

    Used by the fast path to ensure the cached index belongs to the
    caller's corpus (multiple ``MemKraft`` instances may share the
    singleton in long-running processes or test suites).
    """
    h = hashlib.blake2b(digest_size=16)
    for p in sorted(files, key=lambda x: str(x)):
        h.update(str(p).encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.digest()


def _read_doc_tf(
    path: Path,
    search_tokens_fn: Callable[[str], list],
    read_text_fn: Optional[Callable[[Path], Optional[str]]],
) -> typing.Optional[tuple[Dict[str, int], int]]:
    """Read one document and return its token-frequency map + length."""
    try:
        if read_text_fn is not None:
            text = read_text_fn(path)
            if text is None:
                return None
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    tokens = search_tokens_fn(text.lower())
    tf_map: Dict[str, int] = {}
    for token in tokens:
        tf_map[token] = tf_map.get(token, 0) + 1
    return tf_map, len(tokens)


# ── Persistent token cache (4.2.2) ─────────────────────────────────
# A cold process used to re-read and re-tokenize every markdown file before
# its first search (~2-4 s on a 30k-file Hermes store).  Token-frequency maps
# are persisted per document, keyed by (mtime_ns, size), so a cold build only
# re-reads documents whose stat changed.  The file is a disposable cache:
# any mismatch or corruption falls back to a normal rebuild.
_PERSIST_FORMAT = 1


def _persist_enabled() -> bool:
    return os.environ.get("MEMKRAFT_INDEX_CACHE", "on").strip().lower() not in {"0", "off", "false", "no"}


def _tokenizer_key(search_tokens_fn: Callable[[str], list]) -> str:
    fn = getattr(search_tokens_fn, "__func__", search_tokens_fn)
    owner = getattr(search_tokens_fn, "__self__", None)
    parts = [
        getattr(fn, "__module__", "") or "",
        getattr(fn, "__qualname__", "") or "",
        type(owner).__module__ + "." + type(owner).__qualname__ if owner is not None else "",
    ]
    try:
        from ._core_search_helpers import _SEARCH_TOKEN_RE
        parts.append(_SEARCH_TOKEN_RE.pattern)
    except Exception:  # pragma: no cover - helper layout changed
        parts.append("?")
    return hashlib.blake2b("\x00".join(parts).encode("utf-8", "replace"), digest_size=16).hexdigest()


def _load_persisted(path: Path, tok_key: str) -> Dict[str, Any]:
    try:
        with open(path, "rb") as handle:
            payload = marshal.loads(zlib.decompress(handle.read()))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # corrupt / truncated / foreign file
        log.debug("corpus token cache unreadable at %s: %s", path, exc)
        return {}
    if (
        not isinstance(payload, dict)
        or payload.get("format") != _PERSIST_FORMAT
        or payload.get("tokenizer") != tok_key
        or not isinstance(payload.get("docs"), dict)
    ):
        return {}
    return payload


def _save_persisted(path: Path, tok_key: str, docs: Dict[str, tuple], index: "CorpusIndex") -> None:
    try:
        derived = {
            "fingerprint": index.fingerprint,
            "paths": [str(p) for p in index.doc_id_map],
            "content_postings": index.content_postings,
            "filename_postings": index.filename_postings,
        }
        blob = zlib.compress(marshal.dumps(
            {"format": _PERSIST_FORMAT, "tokenizer": tok_key, "docs": docs, "derived": derived}), 1)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("{}.{}.{}.tmp".format(path.name, os.getpid(), threading.get_ident()))
        with open(tmp, "wb") as handle:
            handle.write(blob)
        os.replace(tmp, path)
    except Exception as exc:  # cache is best-effort; never fail a search
        log.debug("corpus token cache not written to %s: %s", path, exc)
        try:
            tmp.unlink()  # type: ignore[possibly-undefined]
        except Exception:
            pass


def _build_index_reusing_tokens(
    items,
    search_tokens_fn: Callable[[str], list],
    read_text_fn: Optional[Callable[[Path], Optional[str]]],
    fingerprint: bytes,
    persist_path: Optional[Path],
    previous: Optional["CorpusIndex"],
) -> "CorpusIndex":
    """Build an index, re-reading only documents whose stat changed.

    Token maps are reused from the in-memory ``previous`` index first, then
    from the on-disk cache at ``persist_path``.  The result is identical to
    :func:`_build_index` over the same items.
    """
    tok_key = _tokenizer_key(search_tokens_fn)
    known: Dict[str, tuple] = {}
    if previous is not None:
        for path, (mtime_ns, size) in previous.doc_stat.items():
            tf_map = previous.doc_token_freqs.get(path)
            if tf_map is not None:
                known[str(path)] = (mtime_ns, size, tf_map, previous.doc_lengths.get(path, 0))
    payload: Dict[str, Any] = {}
    if persist_path is not None:
        payload = _load_persisted(persist_path, tok_key)
    persisted: Dict[str, tuple] = payload.get("docs") or {}
    derived = payload.get("derived")
    if previous is None and isinstance(derived, dict) and derived.get("fingerprint") == fingerprint:
        restored = _restore_derived(items, persisted, derived, fingerprint)
        if restored is not None:
            return restored

    doc_token_freqs: Dict[Path, Dict[str, int]] = {}
    doc_lengths: Dict[Path, int] = {}
    out_docs: Dict[str, tuple] = {}
    reread = 0
    for path, stat in items:
        key = str(path)
        mtime_ns, size = stat["mtime_ns"], stat["size"]
        entry = known.get(key) or persisted.get(key)
        if entry is not None and entry[0] == mtime_ns and entry[1] == size:
            tf_map, doc_len = entry[2], entry[3]
        else:
            parsed = _read_doc_tf(path, search_tokens_fn, read_text_fn)
            reread += 1
            if parsed is None:
                continue
            tf_map, doc_len = parsed
        doc_token_freqs[path] = tf_map
        doc_lengths[path] = doc_len
        out_docs[key] = (mtime_ns, size, tf_map, doc_len)

    index = _derive_index_from_token_maps(
        doc_token_freqs=doc_token_freqs,
        doc_lengths=doc_lengths,
        items=items,
        search_tokens_fn=search_tokens_fn,
        fingerprint=fingerprint,
    )
    stale_derived = not (isinstance(derived, dict) and derived.get("fingerprint") == fingerprint)
    if persist_path is not None and (reread or stale_derived or set(out_docs) != set(persisted)):
        _save_persisted(persist_path, tok_key, out_docs, index)
    return index


def _restore_derived(items, docs: Dict[str, tuple], derived: Dict[str, Any], fingerprint: bytes):
    """Rebuild a :class:`CorpusIndex` straight from a persisted snapshot.

    Only used when the persisted corpus fingerprint equals the live one, so
    every (path, mtime_ns, size) is identical to when it was saved.  Returns
    ``None`` on any structural mismatch so the caller rebuilds normally.
    """
    try:
        path_strs = derived["paths"]
        content_postings = derived["content_postings"]
        filename_postings = derived["filename_postings"]
        by_str = {str(path): path for path, _ in items}
        doc_id_map = [by_str[p] for p in path_strs]
        doc_token_freqs: Dict[Path, Dict[str, int]] = {}
        doc_lengths: Dict[Path, int] = {}
        total_tokens = 0
        for key, path in zip(path_strs, doc_id_map):
            entry = docs[key]
            doc_token_freqs[path] = entry[2]
            doc_lengths[path] = entry[3]
            total_tokens += entry[3]
    except (KeyError, TypeError, IndexError):
        return None
    doc_to_id = {path: i for i, path in enumerate(doc_id_map)}
    filename_lower_map = {path: path.stem.lower().replace("-", " ") for path in doc_id_map}
    token_doc_freq = {token: len(posting) for token, posting in content_postings.items()}
    doc_count = max(len(doc_id_map), 1)
    token_bloom = set(content_postings)
    token_bloom.update(filename_postings)
    return CorpusIndex(
        doc_count=doc_count,
        avg_doc_len=(total_tokens / doc_count) if total_tokens > 0 else 0.0,
        token_doc_freq=token_doc_freq,
        doc_token_freqs=doc_token_freqs,
        doc_lengths=doc_lengths,
        fingerprint=fingerprint,
        path_set_hash=_compute_path_set_hash(path for path, _ in items),
        doc_stat={path: (stat["mtime_ns"], stat["size"]) for path, stat in items},
        file_list=[path for path, _ in items],
        content_postings=content_postings,
        filename_postings=filename_postings,
        filename_lower=filename_lower_map,
        token_bloom=token_bloom,
        filename_corpus="\x00".join(filename_lower_map.values()),
        doc_id_map=doc_id_map,
        doc_to_id=doc_to_id,
    )


def _derive_index_from_token_maps(
    doc_token_freqs: Dict[Path, Dict[str, int]],
    doc_lengths: Dict[Path, int],
    items: list[tuple[Path, dict]],
    search_tokens_fn: Callable[[str], list],
    fingerprint: bytes,
) -> CorpusIndex:
    """Recompute global index structures from per-document token maps."""
    token_doc_freq: Dict[str, int] = {}
    content_postings: Dict[str, list] = {}
    filename_postings: Dict[str, list] = {}
    filename_lower_map: Dict[Path, str] = {}
    doc_id_map: list = []
    doc_to_id: Dict[Path, int] = {}
    total_tokens = 0

    # Hot loop on cold start (~2M token visits on a 30k-doc store): bind
    # lookups locally and derive document frequency from posting lengths
    # afterwards instead of updating a second dict per token.
    postings_get = content_postings.get
    for path, _stat in items:
        tf_map = doc_token_freqs.get(path)
        if tf_map is None:
            continue
        doc_id = len(doc_id_map)
        doc_id_map.append(path)
        doc_to_id[path] = doc_id
        total_tokens += doc_lengths.get(path, 0)
        for token in tf_map:
            posting = postings_get(token)
            if posting is None:
                content_postings[token] = [doc_id]
            else:
                posting.append(doc_id)
        fname_lower = path.stem.lower().replace("-", " ")
        filename_lower_map[path] = fname_lower
        for token in search_tokens_fn(fname_lower):
            filename_postings.setdefault(token, []).append(doc_id)
    for token, posting in content_postings.items():
        token_doc_freq[token] = len(posting)

    valid_docs = len(doc_id_map)
    doc_count = max(valid_docs, 1)
    avg_doc_len = (total_tokens / doc_count) if total_tokens > 0 else 0.0
    token_bloom = set(content_postings.keys())
    token_bloom.update(filename_postings.keys())

    return CorpusIndex(
        doc_count=doc_count,
        avg_doc_len=avg_doc_len,
        token_doc_freq=token_doc_freq,
        doc_token_freqs=doc_token_freqs,
        doc_lengths=doc_lengths,
        fingerprint=fingerprint,
        path_set_hash=_compute_path_set_hash(path for path, _ in items),
        doc_stat={path: (stat["mtime_ns"], stat["size"]) for path, stat in items},
        file_list=[path for path, _ in items],
        content_postings=content_postings,
        filename_postings=filename_postings,
        filename_lower=filename_lower_map,
        token_bloom=token_bloom,
        filename_corpus="\x00".join(filename_lower_map.values()),
        doc_id_map=doc_id_map,
        doc_to_id=doc_to_id,
    )


def _try_incremental_update(
    cached: CorpusIndex,
    items: list[tuple[Path, dict]],
    fingerprint: bytes,
    pending_paths: Set[Path],
    search_tokens_fn: Callable[[str], list],
    read_text_fn: Optional[Callable[[Path], Optional[str]]],
    same_corpus: bool = False,
    persisted: bool = False,
) -> typing.Optional[CorpusIndex]:
    """Return an updated index if all observed changes match pending paths.

    With ``same_corpus`` the caller knows ``cached`` was built for this very
    corpus, so the stat comparison alone decides what to re-read and changes
    need not be pending.  That is the normal case in a host serving several
    corpora: the pending set is dropped whenever another corpus is searched.
    """
    current_stat = {path: (stat["mtime_ns"], stat["size"]) for path, stat in items}
    current_paths = set(current_stat)
    cached_paths = set(cached.doc_stat)
    changed_paths = {
        path
        for path in (current_paths | cached_paths)
        if cached.doc_stat.get(path) != current_stat.get(path)
    }
    # macOS temp directories commonly have two valid spellings
    # (``/var/...`` and ``/private/var/...``).  Watch paths may be resolved
    # while the corpus snapshot retains the original spelling, so compare
    # path identity through realpath but keep the snapshot paths as keys.
    pending_identities = {os.path.realpath(str(path)) for path in pending_paths}
    changed_identities = {os.path.realpath(str(path)) for path in changed_paths}
    if not changed_paths:
        return None
    if not same_corpus and not changed_identities.issubset(pending_identities):
        return None
    unsaved = cached.unsaved_docs + len(changed_paths)
    if persisted and unsaved > _MAX_UNSAVED_DOCS:
        return None

    doc_token_freqs = dict(cached.doc_token_freqs)
    doc_lengths = dict(cached.doc_lengths)
    for path in changed_paths:
        doc_token_freqs.pop(path, None)
        doc_lengths.pop(path, None)
        if path not in current_paths:
            continue
        parsed = _read_doc_tf(path, search_tokens_fn, read_text_fn)
        if parsed is None:
            continue
        tf_map, doc_len = parsed
        doc_token_freqs[path] = tf_map
        doc_lengths[path] = doc_len

    updated = _derive_index_from_token_maps(
        doc_token_freqs=doc_token_freqs,
        doc_lengths=doc_lengths,
        items=items,
        search_tokens_fn=search_tokens_fn,
        fingerprint=fingerprint,
    )
    updated.unsaved_docs = unsaved
    return updated


def _build_index(
    items: list[tuple[Path, dict]],
    search_tokens_fn: Callable[[str], list],
    read_text_fn: Optional[Callable[[Path], Optional[str]]],
    fingerprint: bytes,
) -> CorpusIndex:
    """Build a fresh :class:`CorpusIndex` from the given file list."""
    token_doc_freq: Dict[str, int] = {}
    doc_token_freqs: Dict[Path, Dict[str, int]] = {}
    doc_lengths: Dict[Path, int] = {}
    total_tokens = 0
    valid_docs = 0
    # v2.9 — postings (inverted index) built alongside the BM25 stats.
    # v2.9.1 — postings hold int doc_ids, not Path objects.  doc_id
    # is assigned on first encounter (sequential, starting at 0).
    content_postings: Dict[str, list] = {}
    filename_postings: Dict[str, list] = {}
    filename_lower_map: Dict[Path, str] = {}
    doc_id_map: list = []   # doc_id -> Path
    doc_to_id: Dict[Path, int] = {}  # Path -> doc_id

    for md, _stat in items:
        try:
            if read_text_fn is not None:
                text = read_text_fn(md)
                if text is None:
                    continue
                doc_text = text.lower()
            else:
                doc_text = md.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        # v2.9.1: assign doc_id for this document.  Used by postings.
        doc_id = len(doc_id_map)
        doc_id_map.append(md)
        doc_to_id[md] = doc_id

        doc_tok_list = search_tokens_fn(doc_text)
        tf_map: Dict[str, int] = {}
        for t in doc_tok_list:
            tf_map[t] = tf_map.get(t, 0) + 1
        doc_token_freqs[md] = tf_map
        doc_lengths[md] = len(doc_tok_list)
        total_tokens += len(doc_tok_list)
        for t in tf_map:
            token_doc_freq[t] = token_doc_freq.get(t, 0) + 1
            # v2.9: same iteration — build content posting list (int doc_ids).
            posting = content_postings.get(t)
            if posting is None:
                content_postings[t] = [doc_id]
            else:
                posting.append(doc_id)
        # v2.9: filename postings.  Mirror search()'s filename_lower
        # derivation (stem, hyphens→spaces, lowered) so candidate
        # selection matches scoring exactly.
        fname_lower = md.stem.lower().replace("-", " ")
        filename_lower_map[md] = fname_lower
        for ft in search_tokens_fn(fname_lower):
            posting = filename_postings.get(ft)
            if posting is None:
                filename_postings[ft] = [doc_id]
            else:
                posting.append(doc_id)
        valid_docs += 1

    # Mirror the legacy semantics: ``doc_count = max(len(all_files), 1)``
    # so BM25 IDF never divides by zero on an empty corpus.
    doc_count = max(valid_docs, 1)
    avg_doc_len = (total_tokens / doc_count) if total_tokens > 0 else 0.0

    # v2.9.0 — Bloom filter assembly.  Union of every content posting
    # key and filename posting key — i.e. every token that any doc in
    # the corpus contains.  Plus a single concatenated string of all
    # filename_lower values (NUL-separated to prevent cross-file
    # substring leakage) so the early-exit gate can answer
    # "does ``query_lower`` appear in ANY filename?" in O(1) amortized.
    _bloom: set = set()
    _bloom.update(content_postings.keys())
    _bloom.update(filename_postings.keys())
    _fn_corpus = "\x00".join(filename_lower_map.values())

    return CorpusIndex(
        doc_count=doc_count,
        avg_doc_len=avg_doc_len,
        token_doc_freq=token_doc_freq,
        doc_token_freqs=doc_token_freqs,
        doc_lengths=doc_lengths,
        fingerprint=fingerprint,
        path_set_hash=_compute_path_set_hash(p for p, _ in items),
        doc_stat={p: (s["mtime_ns"], s["size"]) for p, s in items},
        file_list=[p for p, _ in items],
        content_postings=content_postings,
        filename_postings=filename_postings,
        filename_lower=filename_lower_map,
        token_bloom=_bloom,
        filename_corpus=_fn_corpus,
        doc_id_map=doc_id_map,
        doc_to_id=doc_to_id,
    )


class _LazyItems:
    """Defer ``Path`` construction until the index really must be (re)built."""

    __slots__ = ("_snapshot", "_items")

    def __init__(self, snapshot):
        self._snapshot = snapshot
        self._items = None

    def _get(self):
        if self._items is None:
            self._items = _items_from_snapshot(self._snapshot)
        return self._items

    def __iter__(self):
        return iter(self._get())

    def __len__(self):
        return len(self._snapshot)

    def __getitem__(self, index):
        return self._get()[index]


def _scan_corpus(all_md_files_fn, stat_snapshot_fn):
    """Return ``(fingerprint, path_set_hash, items)`` for the current corpus."""
    if stat_snapshot_fn is not None:
        snapshot = stat_snapshot_fn()
        fingerprint, path_hash = _fingerprint_from_snapshot(snapshot)
        return fingerprint, path_hash, _LazyItems(snapshot)
    files = list(all_md_files_fn())
    fingerprint, items = _compute_fingerprint(files)
    return fingerprint, _compute_path_set_hash(files), items


def get_corpus_index(
    all_md_files_fn: Callable[[], Iterable[Path]],
    search_tokens_fn: Callable[[str], list],
    read_text_fn: Optional[Callable[[Path], Optional[str]]] = None,
    trust_write_hooks: bool = False,
    stat_snapshot_fn: Optional[Callable[[], list]] = None,
    persist_path: Optional[Path] = None,
    corpus_key: str = "",
) -> CorpusIndex:
    """Return the cached :class:`CorpusIndex`, rebuilding on change.

    Parameters
    ----------
    all_md_files_fn:
        Zero-arg callable returning an iterable of markdown ``Path``
        objects (typically ``MemKraft._all_md_files``).
    search_tokens_fn:
        Tokenizer used for BM25 (typically ``MemKraft._search_tokens``).
    read_text_fn:
        Optional reader (e.g. ``MemKraft._safe_read``) — when supplied
        we go through the bounded LRU read cache, which makes the
        first build cheaper too.  When ``None`` we read directly via
        ``Path.read_text``.
    trust_write_hooks:
        v2.8.1.  When ``True``, the caller promises that every write
        which mutates a corpus markdown file also invokes
        :func:`invalidate` (directly or via
        ``_ReadCache.invalidate``).  This lets ``get_corpus_index``
        skip the per-file ``stat()`` fingerprint pass when no writes
        have happened since the cached build — the fast path that
        powers the search hot loop.

        When ``False`` (the default, used by tests and callers that
        mutate corpus files directly without going through MemKraft's
        write API), the legacy fingerprint check always runs so a
        bare ``Path.write_text`` outside the library still invalidates
        the cache.
    stat_snapshot_fn:
        Optional zero-arg callable returning the sorted
        ``[(path_str, mtime_ns, size), ...]`` corpus snapshot.  When given,
        the fingerprint is computed from it directly (no per-file ``Path``
        objects, no second ``stat``) and ``Path`` items are only built when
        the index actually has to be rebuilt.  Must describe the same file
        set as ``all_md_files_fn``.
    persist_path:
        Optional file for the persistent per-document token cache.  When
        given (and ``MEMKRAFT_INDEX_CACHE`` is not ``off``), a rebuild reuses
        token maps for documents whose ``(mtime_ns, size)`` is unchanged and
        re-reads only the rest.

    Returns
    -------
    CorpusIndex
        Treat as read-only.  Mutating it corrupts subsequent searches.
    """
    global _INDEX_CACHE, _BUILD_HITS, _BUILD_MISSES, _INDEX_GENERATION, _FAST_HITS, _INCREMENTAL_UPDATES
    global _VERIFIED_AT, _VERIFIED_KEY, _TTL_HITS

    if corpus_key and not _disabled():
        with _KEYED_LOCK:
            with _INDEX_LOCK:
                _activate(corpus_key)
            return _get_corpus_index_keyed(
                all_md_files_fn, search_tokens_fn, read_text_fn, trust_write_hooks,
                stat_snapshot_fn, persist_path, corpus_key,
            )
    return _get_corpus_index_keyed(
        all_md_files_fn, search_tokens_fn, read_text_fn, trust_write_hooks,
        stat_snapshot_fn, persist_path, corpus_key,
    )


def _activate(corpus_key: str) -> None:
    """Make ``corpus_key`` the corpus held in the singleton.  Caller holds ``_INDEX_LOCK``."""
    global _INDEX_CACHE, _INDEX_GENERATION, _ACTIVE_KEY, _VERIFIED_KEY, _SLOT_SWAPS
    if corpus_key == _ACTIVE_KEY:
        return
    if _ACTIVE_KEY and _INDEX_CACHE is not None:
        _SLOTS.pop(_ACTIVE_KEY, None)
        _SLOTS[_ACTIVE_KEY] = _INDEX_CACHE
        while len(_SLOTS) > _MAX_SLOTS:
            _SLOTS.pop(next(iter(_SLOTS)))
    _INDEX_CACHE = _SLOTS.pop(corpus_key, None)
    # Force a fingerprint check: writes recorded while another corpus was
    # active are not attributable, so nothing parked is trusted blindly.
    _INDEX_GENERATION = -1
    _VERIFIED_KEY = ""
    _PENDING_INVALIDATIONS.clear()
    _ACTIVE_KEY = corpus_key
    _SLOT_SWAPS += 1


def _get_corpus_index_keyed(
    all_md_files_fn, search_tokens_fn, read_text_fn, trust_write_hooks,
    stat_snapshot_fn, persist_path, corpus_key,
) -> CorpusIndex:
    global _INDEX_CACHE, _BUILD_HITS, _BUILD_MISSES, _INDEX_GENERATION, _FAST_HITS, _INCREMENTAL_UPDATES
    global _VERIFIED_AT, _VERIFIED_KEY, _TTL_HITS

    if trust_write_hooks and corpus_key and _STAT_TTL > 0 and not _disabled():
        with _INDEX_LOCK:
            cached = _INDEX_CACHE
            if (
                cached is not None
                and _INDEX_GENERATION == _WRITE_GENERATION
                and _VERIFIED_KEY == corpus_key
                and (time.monotonic() - _VERIFIED_AT) < _STAT_TTL
            ):
                _TTL_HITS += 1
                _BUILD_HITS += 1
                return cached

    result = _get_corpus_index_scanned(
        all_md_files_fn, search_tokens_fn, read_text_fn, trust_write_hooks,
        stat_snapshot_fn, persist_path, corpus_key,
    )
    if trust_write_hooks and corpus_key:
        with _INDEX_LOCK:
            if _INDEX_CACHE is result and _INDEX_GENERATION == _WRITE_GENERATION:
                _VERIFIED_AT = time.monotonic()
                _VERIFIED_KEY = corpus_key
            else:
                _VERIFIED_KEY = ""
    return result


def _get_corpus_index_scanned(
    all_md_files_fn, search_tokens_fn, read_text_fn, trust_write_hooks, stat_snapshot_fn, persist_path,
    corpus_key="",
) -> CorpusIndex:
    global _INDEX_CACHE, _BUILD_HITS, _BUILD_MISSES, _INDEX_GENERATION, _FAST_HITS, _INCREMENTAL_UPDATES

    if trust_write_hooks and not _disabled():
        # v2.8.1 fast path: if no writes have happened since the
        # cached index was built AND the corpus file-set hash matches
        # (same MemKraft instance / same corpus), skip the per-file
        # ``stat()`` fingerprint pass entirely.  ``invalidate()``
        # (called from write paths) bumps ``_WRITE_GENERATION``; the
        # path-set check guards against singleton bleed across
        # MemKraft instances (e.g. in long-running test runs).
        fingerprint, path_hash, items = _scan_corpus(all_md_files_fn, stat_snapshot_fn)
        with _INDEX_LOCK:
            cached = _INDEX_CACHE
            if (
                cached is not None
                and _INDEX_GENERATION == _WRITE_GENERATION
                and cached.path_set_hash == path_hash
                and cached.fingerprint == fingerprint
            ):
                _FAST_HITS += 1
                _BUILD_HITS += 1
                return cached
            observed_generation = _WRITE_GENERATION
            pending_snapshot = set(_PENDING_INVALIDATIONS)
    elif not _disabled():
        # Legacy slow-but-safe path: fingerprint scan always runs.
        with _INDEX_LOCK:
            observed_generation = _WRITE_GENERATION
            pending_snapshot = set(_PENDING_INVALIDATIONS)
        fingerprint, _path_hash, items = _scan_corpus(all_md_files_fn, stat_snapshot_fn)
    else:
        observed_generation = -1
        pending_snapshot = set()
        fingerprint, _path_hash, items = _scan_corpus(all_md_files_fn, stat_snapshot_fn)

    if _disabled():
        # Always rebuild; do not touch the cache so unit tests can
        # observe the disabled path without state bleed.
        _BUILD_MISSES += 1
        return _build_index(items, search_tokens_fn, read_text_fn, fingerprint)

    with _INDEX_LOCK:
        cached = _INDEX_CACHE
        if cached is not None and cached.fingerprint == fingerprint:
            _INDEX_GENERATION = observed_generation
            _PENDING_INVALIDATIONS.clear()
            _BUILD_HITS += 1
            return cached
        if trust_write_hooks and cached is not None and (pending_snapshot or corpus_key):
            incremental = _try_incremental_update(
                cached,
                items,
                fingerprint,
                pending_snapshot,
                search_tokens_fn,
                read_text_fn,
                same_corpus=bool(corpus_key),
                persisted=persist_path is not None and _persist_enabled(),
            )
            if incremental is not None:
                _INDEX_CACHE = incremental
                _INDEX_GENERATION = observed_generation
                _PENDING_INVALIDATIONS.difference_update(pending_snapshot)
                _INCREMENTAL_UPDATES += 1
                _BUILD_HITS += 1
                return incremental

    # Build outside the lock — tokenization can be expensive on large
    # corpora and we don't want to block other threads' fingerprint
    # checks while we work.
    if persist_path is not None and _persist_enabled():
        with _INDEX_LOCK:
            previous = _INDEX_CACHE
        fresh = _build_index_reusing_tokens(
            items, search_tokens_fn, read_text_fn, fingerprint, Path(persist_path), previous,
        )
    else:
        fresh = _build_index(items, search_tokens_fn, read_text_fn, fingerprint)

    with _INDEX_LOCK:
        # Re-check: another thread may have built the same fingerprint
        # while we were working.  If so, prefer the existing instance
        # to keep dict identity stable for downstream callers.
        existing = _INDEX_CACHE
        if existing is not None and existing.fingerprint == fingerprint:
            _BUILD_HITS += 1
            return existing
        _INDEX_CACHE = fresh
        _INDEX_GENERATION = observed_generation
        _PENDING_INVALIDATIONS.clear()
        _BUILD_MISSES += 1
        return fresh


def set_stat_ttl(seconds: float) -> None:
    """Allow trusted searches to reuse a verified corpus scan for ``seconds``."""
    global _STAT_TTL
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        value = 0.0
    _STAT_TTL = value if value > 0 else 0.0


def invalidate(path: Optional[Path] = None) -> None:
    """Mark the corpus as dirty (v2.8.1 write-path hook).

    Called from write paths (``track``, ``update``, ``fact_add``, …)
    when a markdown file is created, modified, or deleted.  Bumping
    the generation counter forces the next ``get_corpus_index`` call
    to re-fingerprint and rebuild as needed.

    When ``path`` is supplied, trusted callers may use it for an
    incremental single-file index update on the next
    ``get_corpus_index(..., trust_write_hooks=True)`` call.
    """
    global _WRITE_GENERATION
    with _INDEX_LOCK:
        _WRITE_GENERATION += 1
        if path is not None:
            _PENDING_INVALIDATIONS.add(Path(path))


def snapshot() -> Optional[Dict[str, Any]]:
    """Return a read-only view of the cached index identity, or ``None``.

    Used by the freshness diagnostics (v3.2) to compare the in-memory
    BM25 state against canonical markdown without touching the cache.
    ``None`` means "never built in this process" — the BM25 index is
    in-memory only, so that is the honest answer, not "missing file".
    """
    with _INDEX_LOCK:
        cached = _INDEX_CACHE
        if cached is None:
            return None
        return {
            "fingerprint": cached.fingerprint,
            "doc_stat": dict(cached.doc_stat),
        }


def reset_for_tests() -> None:
    """Drop the singleton + counters.  Test helper only."""
    global _INDEX_CACHE, _BUILD_HITS, _BUILD_MISSES, _INDEX_GENERATION, _WRITE_GENERATION, _FAST_HITS, _INCREMENTAL_UPDATES
    with _INDEX_LOCK:
        _INDEX_CACHE = None
        _BUILD_HITS = 0
        _BUILD_MISSES = 0
        _INDEX_GENERATION = -1
        _WRITE_GENERATION = 0
        _FAST_HITS = 0
        _PENDING_INVALIDATIONS.clear()
        _INCREMENTAL_UPDATES = 0
        global _ACTIVE_KEY, _SLOT_SWAPS
        _ACTIVE_KEY = ""
        _SLOTS.clear()
        _SLOT_SWAPS = 0
    global _STAT_TTL, _VERIFIED_AT, _VERIFIED_KEY, _TTL_HITS
    _STAT_TTL = 0.0
    _VERIFIED_AT = 0.0
    _VERIFIED_KEY = ""
    _TTL_HITS = 0


def stats() -> Dict[str, Any]:
    """Diagnostic counters."""
    with _INDEX_LOCK:
        cached = _INDEX_CACHE
        return {
            "cached": cached is not None,
            "doc_count": cached.doc_count if cached is not None else 0,
            "avg_doc_len": cached.avg_doc_len if cached is not None else 0.0,
            "build_hits": _BUILD_HITS,
            "build_misses": _BUILD_MISSES,
            "fast_hits": _FAST_HITS,
            "incremental_updates": _INCREMENTAL_UPDATES,
            "ttl_hits": _TTL_HITS,
            "parked_corpora": len(_SLOTS),
            "slot_swaps": _SLOT_SWAPS,
            "stat_ttl": _STAT_TTL,
            "write_generation": _WRITE_GENERATION,
            "index_generation": _INDEX_GENERATION,
            "disabled": _disabled(),
        }
