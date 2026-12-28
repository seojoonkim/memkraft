"""Optional cross-encoder rerank for Hermes recall (``prefetch``).

Lexical recall picks candidates by shared words, so a short message such as
"참고할 거 있는지 봐바" pulls unrelated past link reviews into the five recall
slots.  A replay of 70 live Zeon queries (350 injected lines, judged blind)
found 198 lines (57%) unrelated to the turn; the lexical score could not
separate them (a no-loss score cutoff removed 3%).  Rescoring a top-20 lexical
pool with a multilingual cross-encoder and dropping pairs below 0.1 cut the
unrelated lines to 34 while the clearly useful lines went 84 -> 87.

Off by default: it needs ``sentence-transformers`` (the ``embedding`` extra)
and a local model.  Enable with ``MEMKRAFT_HERMES_RECALL_RERANK=<model id>``
(e.g. ``BAAI/bge-reranker-v2-m3``).  Every failure falls back to the lexical
order, so recall never gets worse than it is without the reranker.
"""
from __future__ import annotations

import os
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence

_FALSE_VALUES = {"", "0", "off", "false", "no", "none"}
DEFAULT_MIN_SCORE = 0.1
DEFAULT_POOL = 12
_SNIPPET_CHARS = 600

_LOCK = threading.Lock()
_SCORERS: Dict[str, Optional[Callable[[str, Sequence[str]], List[float]]]] = {}


def rerank_model() -> str:
    raw = os.environ.get("MEMKRAFT_HERMES_RECALL_RERANK", "").strip()
    return "" if raw.lower() in _FALSE_VALUES else raw


def min_score() -> float:
    raw = os.environ.get("MEMKRAFT_HERMES_RECALL_RERANK_MIN", "")
    try:
        return max(0.0, float(raw)) if raw.strip() else DEFAULT_MIN_SCORE
    except ValueError:
        return DEFAULT_MIN_SCORE


def pool_size() -> int:
    raw = os.environ.get("MEMKRAFT_HERMES_RECALL_RERANK_POOL", "")
    try:
        return max(1, int(raw)) if raw.strip() else DEFAULT_POOL
    except ValueError:
        return DEFAULT_POOL


def _load_cross_encoder(model: str) -> Callable[[str, Sequence[str]], List[float]]:
    from sentence_transformers import CrossEncoder  # optional dependency

    device = os.environ.get("MEMKRAFT_HERMES_RECALL_RERANK_DEVICE", "").strip() or None
    if device is None:
        try:
            import torch

            if torch.backends.mps.is_available():
                device = "mps"
            elif torch.cuda.is_available():
                device = "cuda"
        except Exception:
            device = None
    encoder = CrossEncoder(model, device=device, max_length=320)

    def score(query: str, texts: Sequence[str]) -> List[float]:
        pairs = [(query, text[:_SNIPPET_CHARS]) for text in texts]
        return [float(value) for value in encoder.predict(pairs, batch_size=32)]

    return score


def get_scorer(model: str) -> Optional[Callable[[str, Sequence[str]], List[float]]]:
    """Return a cached scorer, or ``None`` when the model cannot load."""
    if not model:
        return None
    with _LOCK:
        if model not in _SCORERS:
            try:
                _SCORERS[model] = _load_cross_encoder(model)
            except Exception:
                _SCORERS[model] = None
        return _SCORERS[model]


def warm(model: Optional[str] = None) -> None:
    """Load the model off the request path (called from provider init)."""
    model = model if model is not None else rerank_model()
    if model:
        threading.Thread(target=get_scorer, args=(model,), daemon=True,
                         name="memkraft-rerank-warm").start()


def set_scorer(model: str, scorer: Optional[Callable[[str, Sequence[str]], List[float]]]) -> None:
    """Install a scorer for ``model`` (tests, custom backends)."""
    with _LOCK:
        _SCORERS[model] = scorer


def rerank_hits(query: str, hits: List[Dict[str, Any]],
                model: Optional[str] = None) -> List[Dict[str, Any]]:
    """Order ``hits`` by cross-encoder relevance and drop those below the floor.

    Returns ``hits`` unchanged when reranking is off or fails.  An empty list
    is a valid answer: nothing in the pool was relevant to the turn.
    """
    model = model if model is not None else rerank_model()
    if not model or not hits:
        return hits
    scorer = get_scorer(model)
    if scorer is None:
        return hits
    texts = [str(hit.get("snippet") or hit.get("match") or "") for hit in hits]
    try:
        scores = scorer(query, texts)
    except Exception:
        return hits
    if len(scores) != len(hits):
        return hits
    floor = min_score()
    ranked = sorted(range(len(hits)), key=lambda index: -scores[index])
    return [hits[index] for index in ranked if scores[index] >= floor]
