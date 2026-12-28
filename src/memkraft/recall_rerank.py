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

An environment variable covers a whole process, but one Hermes gateway serves
several profiles.  ``<hermes_home>/memkraft-recall.json`` sets it for one
profile and wins over the environment::

    {"rerank": "BAAI/bge-reranker-v2-m3", "rerank_min": 0.1,
     "platforms": ["telegram"], "stats": true}

``"rerank": "off"`` opts a profile out, ``platforms`` limits it to those Hermes
platforms (a one-shot CLI run should not load a model of several GB), and ``stats``
appends one line per recall (time, counts, outcome; never any text) to
``<hermes_home>/state/memkraft-recall-stats.jsonl``.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

_FALSE_VALUES = {"", "0", "off", "false", "no", "none"}
DEFAULT_MIN_SCORE = 0.1
DEFAULT_POOL = 12
_SNIPPET_CHARS = 600

SETTINGS_FILE = "memkraft-recall.json"
STATS_FILE = Path("state") / "memkraft-recall-stats.jsonl"
# Hermes drops a recall that takes 8 s, and the turn then gets no memory at all.
# On an overloaded Mac (load average 35) scoring took up to 26 s, so a recall
# gives up on the reranker this long after it started and uses the lexical order.
RECALL_DEADLINE_S = 5.0

_LOCK = threading.Lock()
_SCORE_LOCK = threading.Lock()
_SCORERS: Dict[str, Optional[Callable[[str, Sequence[str]], List[float]]]] = {}
_LOADING: set = set()
_LOG = logging.getLogger(__name__)


class Settings(NamedTuple):
    model: str = ""
    min_score: float = DEFAULT_MIN_SCORE
    stats: bool = False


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


def settings_for(hermes_home: Any, platform: str = "") -> Settings:
    """Resolve one profile's settings: its own file first, then the environment.

    An unreadable file turns reranking off for that profile; it must not fall
    through to a process-wide setting the profile meant to override.
    """
    path = Path(str(hermes_home)) / SETTINGS_FILE if hermes_home else None
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path else None
    except FileNotFoundError:
        raw = None
    except (OSError, ValueError):
        return Settings()
    if raw is None:
        return Settings(rerank_model(), min_score())
    if not isinstance(raw, dict):
        return Settings()
    model = raw.get("rerank")
    model = model.strip() if isinstance(model, str) else ""
    platforms = raw.get("platforms")
    if model.lower() in _FALSE_VALUES or (
            platforms is not None
            and (not isinstance(platforms, list) or platform not in platforms)):
        model = ""
    try:
        floor = max(0.0, float(raw.get("rerank_min", DEFAULT_MIN_SCORE)))
    except (TypeError, ValueError):
        floor = DEFAULT_MIN_SCORE
    return Settings(model, floor, raw.get("stats") is True)


def record_stats(hermes_home: Any, **row: Any) -> None:
    """Append one recall measurement for this profile.  Never raises."""
    try:
        path = Path(str(hermes_home)) / STATS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **row}
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
    except Exception:
        pass


def _load_cross_encoder(model: str) -> Callable[[str, Sequence[str]], List[float]]:
    import torch
    from sentence_transformers import CrossEncoder  # optional dependency

    device = os.environ.get("MEMKRAFT_HERMES_RECALL_RERANK_DEVICE", "").strip()
    if not device:
        device = ("mps" if torch.backends.mps.is_available()
                  else "cuda" if torch.cuda.is_available() else "cpu")
    # Half precision on a GPU: after 70 replayed turns the process held 3.2 GB
    # with bge-reranker-v2-m3 instead of 4.3 GB, with the same keep/drop
    # decision on 416 of 416 replayed pairs.
    options: Dict[str, Any] = {"device": device, "max_length": 320}
    if device.split(":")[0] in ("mps", "cuda"):
        options["model_kwargs"] = {"dtype": torch.float16}
    try:
        # A downloaded model needs no network round trips to start.
        encoder = CrossEncoder(model, local_files_only=True, **options)
    except Exception:
        try:
            encoder = CrossEncoder(model, **options)
        except TypeError:  # sentence-transformers without these options
            encoder = CrossEncoder(model, device=device, max_length=320)

    def score(query: str, texts: Sequence[str]) -> List[float]:
        pairs = [(query, text[:_SNIPPET_CHARS]) for text in texts]
        try:
            return [float(value) for value in encoder.predict(
                pairs, batch_size=32, show_progress_bar=False)]
        finally:
            # Scratch buffers otherwise stay allocated between turns (about 1 GB).
            if device.startswith("mps"):
                torch.mps.empty_cache()

    return score


def get_scorer(model: str) -> Optional[Callable[[str, Sequence[str]], List[float]]]:
    """Return a cached scorer, or ``None`` when the model cannot load.

    Loads on first use, which takes seconds: call it off the request path.
    """
    if not model:
        return None
    with _LOCK:
        if model not in _SCORERS:
            try:
                _SCORERS[model] = _load_cross_encoder(model)
            except Exception as exc:
                _LOG.warning("Recall reranker %s failed to load, using lexical order: %s: %s",
                             model, type(exc).__name__, exc)
                _SCORERS[model] = None
        return _SCORERS[model]


def warm(model: Optional[str] = None) -> None:
    """Load the model off the request path (called from provider init)."""
    model = model if model is not None else rerank_model()
    if not model or model in _SCORERS or model in _LOADING:
        return
    _LOADING.add(model)

    def load() -> None:
        try:
            get_scorer(model)
        finally:
            _LOADING.discard(model)

    threading.Thread(target=load, daemon=True, name="memkraft-rerank-warm").start()


def set_scorer(model: str, scorer: Optional[Callable[[str, Sequence[str]], List[float]]]) -> None:
    """Install a scorer for ``model`` (tests, custom backends)."""
    with _LOCK:
        _SCORERS[model] = scorer


def rerank(query: str, hits: List[Dict[str, Any]], model: str, floor: float,
           wait_s: Optional[float] = None) -> Tuple[List[Dict[str, Any]], str]:
    """Return ``(hits, outcome)``; every outcome but ``ok`` keeps the order given.

    Never loads the model itself: a turn that arrives while it is loading
    starts (or joins) the background load and uses the lexical order.  Returns
    within ``wait_s`` even when scoring does not.
    """
    if not model:
        return hits, "off"
    if not hits:
        return hits, "no_hits"
    if model not in _SCORERS:
        warm(model)
        return hits, "loading"
    scorer = _SCORERS[model]
    if scorer is None:
        return hits, "load_failed"
    texts = [str(hit.get("snippet") or hit.get("match") or "") for hit in hits]
    deadline = time.monotonic() + (RECALL_DEADLINE_S if wait_s is None else wait_s)
    # One model instance serves every turn in the process; score one at a time.
    if not _SCORE_LOCK.acquire(timeout=max(0.0, deadline - time.monotonic())):
        return hits, "busy"
    result: Dict[str, List[float]] = {}

    def run() -> None:
        try:
            result["scores"] = scorer(query, texts)
        except Exception:
            pass
        finally:
            _SCORE_LOCK.release()

    worker = threading.Thread(target=run, daemon=True, name="memkraft-rerank-score")
    try:
        worker.start()
    except RuntimeError:
        _SCORE_LOCK.release()
        return hits, "score_error"
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        return hits, "slow"
    scores = result.get("scores")
    if scores is None or len(scores) != len(hits):
        return hits, "score_error"
    ranked = sorted(range(len(hits)), key=lambda index: -scores[index])
    return [hits[index] for index in ranked if scores[index] >= floor], "ok"


def rerank_hits(query: str, hits: List[Dict[str, Any]],
                model: Optional[str] = None) -> List[Dict[str, Any]]:
    """Order ``hits`` by cross-encoder relevance and drop those below the floor.

    Returns ``hits`` unchanged when reranking is off or fails.  An empty list
    is a valid answer: nothing in the pool was relevant to the turn.
    """
    return rerank(query, hits, model if model is not None else rerank_model(), min_score())[0]
