"""Tests for ``_corpus_index`` — singleton BM25 corpus index cache.

Covers:
- First call builds, second call reuses (cache hit).
- Invalidation on file modify / add / delete (mtime/size fingerprint).
- Disabled via ``MEMKRAFT_CORPUS_INDEX_DISABLE`` env var.
- ``mk.search`` results unchanged with cache on vs off (regression).
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from memkraft import MemKraft
from memkraft import _corpus_index as ci
from memkraft._corpus_index import (
    CorpusIndex,
    get_corpus_index,
    reset_for_tests,
    stats,
)


# ── Test helpers ────────────────────────────────────────────────────


def _tokenize(text: str) -> list:
    """Stable tokenizer for unit tests (avoid pulling _search_tokens
    side-effects)."""
    return [w for w in text.lower().split() if len(w) > 1]


def _make_files(root: Path, contents: dict[str, str]) -> Path:
    """Create the given filename → content mapping under ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    for name, body in contents.items():
        (root / name).write_text(body, encoding="utf-8")
    return root


def _list_md(root: Path):
    return list(root.glob("*.md"))


@pytest.fixture(autouse=True)
def _reset_index_cache(monkeypatch):
    """Each test gets a fresh singleton + clean env."""
    monkeypatch.delenv("MEMKRAFT_CORPUS_INDEX_DISABLE", raising=False)
    reset_for_tests()
    yield
    reset_for_tests()


# ── Unit tests on the cache itself ──────────────────────────────────


class TestCacheBuild:
    def test_first_call_builds(self, tmp_path: Path):
        _make_files(tmp_path, {"a.md": "alpha beta gamma", "b.md": "alpha delta"})
        before = stats()
        assert before["build_misses"] == 0
        assert before["build_hits"] == 0

        idx = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        assert isinstance(idx, CorpusIndex)
        assert idx.doc_count == 2
        assert idx.token_doc_freq.get("alpha") == 2
        assert idx.token_doc_freq.get("beta") == 1
        assert idx.fingerprint  # non-empty bytes

        after = stats()
        assert after["build_misses"] == 1
        assert after["build_hits"] == 0

    def test_second_call_is_hit(self, tmp_path: Path):
        _make_files(tmp_path, {"a.md": "alpha beta", "b.md": "alpha gamma"})
        idx1 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        idx2 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        # Same instance — cache hit, not rebuild
        assert idx2 is idx1
        s = stats()
        assert s["build_hits"] == 1
        assert s["build_misses"] == 1

    def test_doc_lengths_and_tf(self, tmp_path: Path):
        _make_files(
            tmp_path,
            {"x.md": "alpha alpha beta", "y.md": "gamma"},
        )
        idx = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        x = tmp_path / "x.md"
        y = tmp_path / "y.md"
        assert idx.doc_lengths[x] == 3
        assert idx.doc_lengths[y] == 1
        assert idx.doc_token_freqs[x]["alpha"] == 2
        assert idx.doc_token_freqs[x]["beta"] == 1
        assert idx.avg_doc_len == pytest.approx((3 + 1) / 2)

    def test_empty_corpus(self, tmp_path: Path):
        idx = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        # Mirrors legacy semantics: doc_count = max(len(all_files), 1)
        assert idx.doc_count == 1
        assert idx.avg_doc_len == 0.0
        assert idx.token_doc_freq == {}


class TestInvalidation:
    def test_modify_invalidates(self, tmp_path: Path):
        _make_files(tmp_path, {"a.md": "alpha", "b.md": "beta"})
        idx1 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        assert idx1.token_doc_freq.get("alpha") == 1
        assert idx1.token_doc_freq.get("delta") is None

        # Modify a.md — fingerprint must change
        time.sleep(0.05)  # ensure mtime ticks on coarse-resolution FS
        (tmp_path / "a.md").write_text("delta", encoding="utf-8")

        idx2 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        assert idx2 is not idx1, "cache should rebuild after modify"
        assert idx2.token_doc_freq.get("alpha") is None
        assert idx2.token_doc_freq.get("delta") == 1

    def test_add_file_invalidates(self, tmp_path: Path):
        _make_files(tmp_path, {"a.md": "alpha"})
        idx1 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        assert idx1.doc_count == 1

        (tmp_path / "b.md").write_text("beta", encoding="utf-8")

        idx2 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        assert idx2 is not idx1
        assert idx2.doc_count == 2
        assert idx2.token_doc_freq.get("beta") == 1

    def test_delete_file_invalidates(self, tmp_path: Path):
        _make_files(tmp_path, {"a.md": "alpha", "b.md": "beta"})
        idx1 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        assert idx1.doc_count == 2

        (tmp_path / "b.md").unlink()

        idx2 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        assert idx2 is not idx1
        assert idx2.doc_count == 1
        assert idx2.token_doc_freq.get("beta") is None

    def test_size_change_invalidates(self, tmp_path: Path):
        # Same mtime granularity-defeating case: write same length first,
        # then a different length.  Size differs → fingerprint differs.
        f = tmp_path / "a.md"
        f.write_text("aaa", encoding="utf-8")
        idx1 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        f.write_text("bb", encoding="utf-8")  # different size
        idx2 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        assert idx2 is not idx1

    def test_trusted_single_file_modify_updates_index_incrementally(self, tmp_path: Path):
        _make_files(tmp_path, {"a.md": "alpha alpha", "b.md": "beta"})
        idx1 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize, trust_write_hooks=True)
        assert idx1.token_doc_freq.get("alpha") == 1
        assert idx1.token_doc_freq.get("delta") is None
        assert stats()["build_misses"] == 1

        changed = tmp_path / "a.md"
        changed.write_text("delta delta", encoding="utf-8")
        ci.invalidate(changed)

        idx2 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize, trust_write_hooks=True)
        assert idx2.token_doc_freq.get("alpha") is None
        assert idx2.token_doc_freq.get("delta") == 1
        assert idx2.doc_token_freqs[changed] == {"delta": 2}
        s = stats()
        assert s["build_misses"] == 1
        assert s["incremental_updates"] == 1

    def test_trusted_single_file_add_updates_index_incrementally(self, tmp_path: Path):
        _make_files(tmp_path, {"a.md": "alpha"})
        idx1 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize, trust_write_hooks=True)
        assert idx1.doc_count == 1

        added = tmp_path / "b.md"
        added.write_text("beta beta", encoding="utf-8")
        ci.invalidate(added)

        idx2 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize, trust_write_hooks=True)
        assert idx2.doc_count == 2
        assert idx2.token_doc_freq.get("beta") == 1
        assert idx2.doc_token_freqs[added] == {"beta": 2}
        s = stats()
        assert s["build_misses"] == 1
        assert s["incremental_updates"] == 1

    def test_trusted_single_file_delete_updates_index_incrementally(self, tmp_path: Path):
        _make_files(tmp_path, {"a.md": "alpha", "b.md": "beta"})
        idx1 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize, trust_write_hooks=True)
        assert idx1.doc_count == 2

        deleted = tmp_path / "b.md"
        deleted.unlink()
        ci.invalidate(deleted)

        idx2 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize, trust_write_hooks=True)
        assert idx2.doc_count == 1
        assert idx2.token_doc_freq.get("beta") is None
        assert deleted not in idx2.doc_token_freqs
        s = stats()
        assert s["build_misses"] == 1
        assert s["incremental_updates"] == 1

    def test_memkraft_write_after_search_uses_incremental_index(self, tmp_path: Path):
        mk = MemKraft(str(tmp_path / "memory"))
        mk.track("Alpha", source="test")
        mk.update("Alpha", "alpha token", source="test")
        mk.search("alpha", cache=False)
        assert stats()["build_misses"] == 1

        mk.track("Beta", source="test")
        mk.update("Beta", "beta token", source="test")
        result = mk.search("beta", cache=False)

        assert any("beta" in r.get("file", "").lower() for r in result)
        s = stats()
        assert s["build_misses"] == 1
        assert s["incremental_updates"] >= 1


class TestEnvDisable:
    def test_disabled_via_env_rebuilds_every_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _make_files(tmp_path, {"a.md": "alpha beta", "b.md": "alpha gamma"})
        monkeypatch.setenv("MEMKRAFT_CORPUS_INDEX_DISABLE", "1")

        idx1 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        idx2 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
        assert idx2 is not idx1, "disabled mode must always rebuild"
        # And the singleton stays empty.
        assert ci._INDEX_CACHE is None

        s = stats()
        assert s["disabled"] is True
        assert s["build_misses"] >= 2

    def test_falsy_values_keep_cache_enabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _make_files(tmp_path, {"a.md": "alpha"})
        for falsy in ("", "0", "false", "False"):
            reset_for_tests()
            monkeypatch.setenv("MEMKRAFT_CORPUS_INDEX_DISABLE", falsy)
            idx1 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
            idx2 = get_corpus_index(lambda: _list_md(tmp_path), _tokenize)
            assert idx2 is idx1, f"falsy value {falsy!r} should keep cache on"


# ── Integration: search() correctness unchanged ─────────────────────


class TestSearchRegression:
    """End-to-end: ``mk.search`` should return identical results
    with the cache enabled vs. forcibly disabled."""

    def _seed(self, mk: MemKraft) -> None:
        mk.track("Alice", source="test")
        mk.update("Alice", "Alice is an engineer who loves matcha", source="test")
        mk.track("Bob", source="test")
        mk.update("Bob", "Bob is a designer who loves coffee", source="test")
        mk.log_event("deploy v2 succeeded", tags="deploy")

    def _strip_volatile(self, results: list[dict]) -> list[tuple]:
        # Compare on (file, tier) — score is float-stable but we keep
        # things minimal in case any helper rounds slightly.
        return [(r.get("file"), r.get("tier"), round(r.get("score", 0), 4)) for r in results]

    def test_search_results_identical_with_and_without_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # First run: cache ON
        monkeypatch.delenv("MEMKRAFT_CORPUS_INDEX_DISABLE", raising=False)
        reset_for_tests()
        mk_on = MemKraft(str(tmp_path / "on"))
        if hasattr(mk_on, "init"):
            mk_on.init()
        self._seed(mk_on)

        queries = ["Alice", "engineer", "matcha", "deploy", "designer coffee"]
        on_results = {q: self._strip_volatile(mk_on.search(q)) for q in queries}

        # Second run on a fresh corpus: cache OFF
        reset_for_tests()
        monkeypatch.setenv("MEMKRAFT_CORPUS_INDEX_DISABLE", "1")
        mk_off = MemKraft(str(tmp_path / "off"))
        if hasattr(mk_off, "init"):
            mk_off.init()
        self._seed(mk_off)
        off_results = {q: self._strip_volatile(mk_off.search(q)) for q in queries}

        # The two corpora live in different base_dirs but the relative
        # file paths and scores must match exactly.
        for q in queries:
            assert on_results[q] == off_results[q], f"divergence on query={q!r}"

    def test_search_after_mutation_picks_up_change(
        self, tmp_path: Path
    ):
        reset_for_tests()
        mk = MemKraft(str(tmp_path))
        if hasattr(mk, "init"):
            mk.init()
        mk.track("Charlie", source="test")
        mk.update("Charlie", "Charlie likes ramen", source="test")
        before = mk.search("ramen")
        assert any("Charlie" in r.get("file", "") or "charlie" in r.get("file", "")
                   for r in before)

        mk.update("Charlie", "Charlie also likes pizza", source="test")
        # Cache must invalidate on file mtime change → "pizza" must
        # surface in subsequent searches.
        after = mk.search("pizza")
        assert any("charlie" in r.get("file", "").lower() for r in after), \
            f"expected Charlie's pizza note to surface, got: {after}"


def test_switching_corpora_reuses_each_index(tmp_path):
    """A host serving two corpora must not rebuild on every switch, and must still see edits."""
    from memkraft import MemKraft
    from memkraft import _corpus_index as ci

    ci.reset_for_tests()
    stores = {}
    for name, word in (("a", "alpha"), ("b", "bravo")):
        mk = MemKraft(str(tmp_path / name))
        for i in range(4):
            mk.track(f"{word.title()}{i}", source="test")
            mk.update(f"{word.title()}{i}", f"{word} token number {i}", source="test")
        stores[name] = mk

    assert stores["a"].search("alpha token", cache=False)
    assert stores["b"].search("bravo token", cache=False)
    misses = ci.stats()["build_misses"]
    for _ in range(3):
        hits_a = stores["a"].search("alpha token", cache=False)
        hits_b = stores["b"].search("bravo token", cache=False)
        assert hits_a and hits_b
        assert not any("bravo" in h["file"].lower() for h in hits_a)
        assert not any("alpha" in h["file"].lower() for h in hits_b)
    after = ci.stats()
    assert after["build_misses"] == misses, "switching corpora rebuilt an unchanged index"
    assert after["slot_swaps"] >= 6

    # A file written behind the library's back while the other corpus is active is still found.
    stores["b"].search("bravo token", cache=False)
    target = next((tmp_path / "a").rglob("*.md")).parent / "zulu-extra.md"
    target.write_text("# Zulu\nzulumarker unique text\n", encoding="utf-8")
    assert any("zulu-extra" in h["file"] for h in stores["a"].search("zulumarker", cache=False))
    ci.reset_for_tests()


def _two_stores(tmp_path):
    from memkraft import MemKraft

    stores = []
    for name, word in (("a", "alpha"), ("b", "bravo")):
        mk = MemKraft(str(tmp_path / name))
        for i in range(4):
            mk.track(f"{word.title()}{i}", source="test")
            mk.update(f"{word.title()}{i}", f"{word} token number {i}", source="test")
        mk.search(f"{word} token", cache=False)
        stores.append(mk)
    return stores


def test_write_then_other_corpus_search_does_not_rebuild(tmp_path, monkeypatch):
    """One gateway serves several profiles: A writes a turn, B searches, A searches."""
    ci.reset_for_tests()
    a, b = _two_stores(tmp_path)
    before = ci.stats()
    loads = []
    real_load = ci._load_persisted
    monkeypatch.setattr(ci, "_load_persisted", lambda *args: loads.append(1) or real_load(*args))

    for n in range(3):
        a.update("Alpha0", f"zulumarker{n} fresh text", source="test")
        b.search("bravo token", cache=False)
        hits = a.search(f"zulumarker{n}", cache=False)
        assert any("alpha0" in h["file"].lower() for h in hits)

    after = ci.stats()
    assert after["build_misses"] == before["build_misses"], "a switch after a write rebuilt the whole index"
    assert after["incremental_updates"] >= before["incremental_updates"] + 3
    assert not loads
    ci.reset_for_tests()


def test_update_after_switch_matches_a_full_rebuild(tmp_path):
    """Changed, added and deleted files, some written behind the library's back."""
    ci.reset_for_tests()
    a, b = _two_stores(tmp_path)
    a.update("Alpha0", "zulumarker fresh text", source="test")
    files = sorted((tmp_path / "a").rglob("*.md"))
    next(f for f in files if "alpha1" in f.name.lower()).unlink()
    (next(f for f in files if "alpha2" in f.name.lower()).parent / "aaa-extra.md").write_text(
        "# Extra\nyankeemarker\n", encoding="utf-8")
    b.search("bravo token", cache=False)
    a.search("zulumarker", cache=False)
    updated = ci._INDEX_CACHE
    assert ci.stats()["incremental_updates"] >= 1

    ci.reset_for_tests()
    for cache in (tmp_path / "a").rglob("corpus-tokens-*.bin"):
        cache.unlink()
    a.search("zulumarker", cache=False)
    rebuilt = ci._INDEX_CACHE
    for field in ("doc_count", "avg_doc_len", "token_doc_freq", "doc_token_freqs", "doc_lengths", "fingerprint",
                  "path_set_hash", "doc_stat", "file_list", "content_postings", "filename_postings",
                  "doc_id_map", "doc_to_id", "filename_lower", "token_bloom", "filename_corpus"):
        assert getattr(updated, field) == getattr(rebuilt, field), field
    ci.reset_for_tests()


def test_token_cache_on_disk_is_refreshed_after_enough_updates(tmp_path, monkeypatch):
    """Updates skip the disk cache, so it is rewritten once they add up (a restart reads it)."""
    ci.reset_for_tests()
    monkeypatch.setattr(ci, "_MAX_UNSAVED_DOCS", 2)
    a, _ = _two_stores(tmp_path)
    saves = []
    real_save = ci._save_persisted
    monkeypatch.setattr(ci, "_save_persisted", lambda *args: saves.append(1) or real_save(*args))
    for n in range(6):
        a.update("Alpha0", f"zulumarker{n} fresh text", source="test")
        a.search(f"zulumarker{n}", cache=False)
    assert 1 <= len(saves) <= 3
    ci.reset_for_tests()
