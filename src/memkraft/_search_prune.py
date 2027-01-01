"""Score upper bounds for top-k search pruning (v2.9.x).

Long queries (multi-KB cron prompts capped to a few hundred chars) often
contain one or two near-universal tokens (``2026``, ``hermes``...).  The
inverted-index candidate set then covers ~every document and ``search``
reads and scores the whole corpus, which took 20-80s on a 43k-doc store.

When only a top-k window is requested we can order candidates by a cheap
score *upper bound* computed from the in-memory TF map (no file read) and
stop once the bound of the next candidate is strictly below the current
k-th best distinct-entity score.  The bound covers every scoring term, so
the visible window, its scores and its order are identical to the full
scan.  Escape hatch: ``MEMKRAFT_DISABLE_TOPK_PRUNE=1``.
"""
from __future__ import annotations

import math
import os
from datetime import date, timedelta
from typing import Callable, Dict, Iterable, List, Optional

_RECENCY_MAX = 0.05
_RECENCY_OLDER = 0.02  # most a note dated a week ago or earlier can get
# Scores are rounded to 2 decimals; keep a margin so rounding can't
# reorder a pruned doc above a kept one.
_ROUND_MARGIN = 0.011
PRUNE_MIN_CANDIDATES = 256


def prune_enabled() -> bool:
    return os.environ.get("MEMKRAFT_DISABLE_TOPK_PRUNE") != "1"


def recency_bound(vocabulary: Iterable[str], today: Optional[date] = None) -> Callable[[Dict[str, int]], float]:
    """Return ``f(doc_tf)``: the largest recency bonus a doc can get, without reading it.

    The full bonus needs a ``**YYYY-MM-DD**`` from the last 7 days or later, so
    that date's year, month and day are all body tokens.  Tokens present without
    forming a date only make the bound looser, never too low.
    """
    today = today or date.today()
    year = str(today.year)
    week = [tuple((today - timedelta(days=n)).isoformat().split("-")) for n in range(7)]
    later_months = {"%02d" % m for m in range(today.month + 1, 13)}
    later_days = {"%02d" % d for d in range(today.day + 1, 32)}
    later_years = {t for t in vocabulary if len(t) == 4 and t > year and t.isdigit()}
    month, months = "%02d" % today.month, {"%02d" % m for m in range(1, 13)}

    def bound(doc_tf: Dict[str, int]) -> float:
        for y, m, d in week:
            if d in doc_tf and m in doc_tf and y in doc_tf:
                return _RECENCY_MAX
        tokens = doc_tf.keys()
        if year in doc_tf and (
            not tokens.isdisjoint(later_months)
            or (month in doc_tf and not tokens.isdisjoint(later_days))
        ):
            return _RECENCY_MAX
        if not tokens.isdisjoint(later_years) and not tokens.isdisjoint(months):
            return _RECENCY_MAX
        return _RECENCY_OLDER

    return bound


def phrase_bounds(query_tokens: List[str], postings: Dict[str, Iterable]) -> Dict:
    """Largest phrase bonus per doc (keys as in ``postings``), without reading files.

    ``search`` looks for "a b" as plain text, so "a" may be the end of a longer
    word and "b" the start of one (Korean endings: "재회상 시간이" contains
    "회상 시간").  A doc can hold the pair only if it has a word ending in "a"
    and a word starting with "b".  Docs that are missing cannot get a bonus.
    """
    pairs = len(query_tokens) - 1
    if pairs < 1:
        return {}
    lefts, rights = tuple(set(query_tokens[:-1])), tuple(set(query_tokens[1:]))
    ends: Dict = {}
    starts: Dict = {}
    for word, docs in postings.items():
        if word.endswith(lefts):
            mask = sum(1 << i for i in range(pairs) if word.endswith(query_tokens[i]))
            for doc in docs:
                ends[doc] = ends.get(doc, 0) | mask
        if word.startswith(rights):
            mask = sum(1 << i for i in range(pairs) if word.startswith(query_tokens[i + 1]))
            for doc in docs:
                starts[doc] = starts.get(doc, 0) | mask
    out = {}
    for doc, mask in ends.items():
        both = mask & starts.get(doc, 0)
        if both:
            out[doc] = 0.15 * bin(both).count("1") / pairs
    return out


def score_upper_bound(
    *,
    md,
    query_lower: str,
    query_tokens: List[str],
    interior_tokens: List[str],
    lin_idf: Dict[str, float],
    log_idf: Dict[str, float],
    total_lin: float,
    doc_tf: Optional[Dict[str, int]],
    bm25: Optional[float] = None,
    recency: float = _RECENCY_MAX,
    phrase: float = 0.15,
) -> float:
    """Upper bound on ``search``'s final score for one candidate doc.

    ``bm25`` is the doc's normalised BM25 score when the caller has it (it needs
    only the in-memory TF map); it replaces the looser per-token maximum.
    ``recency`` is the doc's own limit from :func:`recency_bound`,
    ``phrase`` the one from :func:`phrase_bounds`.
    """
    if doc_tf is None:
        return 2.0  # unknown body tokens: never prune
    filename_lower = md.stem.lower().replace("-", " ")
    if query_lower in filename_lower:
        return 2.0
    # Exact-substring match requires every interior query token to be a
    # body token (it is bordered by separators on both sides in the query,
    # hence in the content too).  If that holds we can't rule it out.
    if not interior_tokens or all(t in doc_tf for t in interior_tokens):
        return 2.0
    fname_tokens = None
    matched_lin = 0.0
    matched_log = 0.0
    for t in query_tokens:
        hit = t in doc_tf
        if not hit:
            if fname_tokens is None:
                from ._core_search_helpers import search_tokens

                fname_tokens = set(search_tokens(filename_lower))
            hit = t in fname_tokens
        if hit:
            matched_lin += lin_idf[t]
            matched_log += log_idf[t]
    total = total_lin or 1.0
    token_ub = matched_lin / total
    # Heading bonus needs ``query_lower`` inside a line, impossible once exact
    # match is ruled out.
    # bm25 term per token < idf_log * (k1+1); normalised by sum(lin)*(k1+1).
    bm25_ub = min(1.0, matched_log / total if bm25 is None else bm25)
    return min(1.0, 0.45 * token_ub + 0.30 * bm25_ub + phrase + recency)


def build_idf_tables(query_tokens: List[str], doc_count: int, token_doc_freq: Dict[str, int]):
    lin: Dict[str, float] = {}
    log: Dict[str, float] = {}
    for t in query_tokens:
        df_lin = token_doc_freq.get(t, 1)
        lin[t] = max(0.1, (doc_count - df_lin + 0.5) / (df_lin + 0.5))
        n = token_doc_freq.get(t, 0)
        val = math.log(((doc_count - n + 0.5) / (n + 0.5)) + 1.0)
        log[t] = val if val > 0 else 0.0
    total_lin = 0.0
    for t in query_tokens:
        total_lin += lin[t]
    return lin, log, total_lin


def kth_best(best_by_stem: Dict[str, float], k: int) -> Optional[float]:
    if len(best_by_stem) < k:
        return None
    import heapq

    return heapq.nlargest(k, best_by_stem.values())[-1]


def can_stop(bound: float, kth: Optional[float]) -> bool:
    return kth is not None and bound + _ROUND_MARGIN < kth
