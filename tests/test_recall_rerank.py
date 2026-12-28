"""Optional cross-encoder rerank must decide which recall notes reach prefetch.

Live replay (70 Zeon queries): 57% of injected recall lines were unrelated to
the turn and the lexical score could not separate them.  With a reranker
configured, prefetch must show the notes the reranker scores relevant, in its
order, and drop the ones under the floor; without one, nothing changes.
"""
import json
import threading
import time

import pytest

pytest.importorskip("agent.memory_provider")

from memkraft import recall_rerank
from memkraft.hermes_provider import MemKraftMemoryProvider

MODEL = "test/fake-reranker"


def _provider(tmp_path, monkeypatch):
    store = tmp_path / "mk"
    monkeypatch.setenv("MEMKRAFT_DIR", str(store))
    monkeypatch.setenv("MEMKRAFT_INSTALL_CHECK", "off")
    monkeypatch.setenv("MEMKRAFT_HERMES_DEV_EXPERIENCE", "off")
    p = MemKraftMemoryProvider()
    p.initialize("s1", hermes_home=str(tmp_path / "home"))
    notes = store / "live-notes"
    notes.mkdir(parents=True, exist_ok=True)
    # Lexically the link-review notes share more words with the query.
    (notes / "a-link1.md").write_text("링크 참고 검토: 링크 참고할 거 있는지 봐바 했던 X 글 검토, 슬롭 디자인 팁.\n", encoding="utf-8")
    (notes / "b-link2.md").write_text("링크 참고 검토: 링크 참고할 거 있는지 봐바 했던 블로그 검토, 글쓰기 팁.\n", encoding="utf-8")
    (notes / "c-turntable.md").write_text("형 턴테이블 링크 참고: AT-LP60XBT, 교체 바늘은 ATN3600L 계열이야.\n", encoding="utf-8")
    return p


def _fake(query, texts):
    return [0.9 if "턴테이블" in text or "바늘" in text else 0.01 for text in texts]


def _files(block):
    return [line.split(":", 1)[0][2:].split(" (")[0] for line in block.splitlines() if line.startswith("- ")]


def test_reranker_drops_unrelated_and_keeps_relevant(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    recall_rerank.set_scorer(MODEL, _fake)
    monkeypatch.setenv("MEMKRAFT_HERMES_RECALL_RERANK", MODEL)
    try:
        files = _files(p.prefetch("턴테이블 바늘 링크 참고할 거 있는지 봐바", session_id="s1"))
    finally:
        recall_rerank.set_scorer(MODEL, None)
    assert files == ["live-notes/c-turntable.md"]


def test_without_reranker_lexical_recall_is_unchanged(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    monkeypatch.delenv("MEMKRAFT_HERMES_RECALL_RERANK", raising=False)
    files = _files(p.prefetch("턴테이블 바늘 링크 참고할 거 있는지 봐바", session_id="s1"))
    assert "live-notes/a-link1.md" in files and "live-notes/c-turntable.md" in files


def test_broken_reranker_falls_back_to_lexical(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)

    def boom(query, texts):
        raise RuntimeError("model crashed")

    recall_rerank.set_scorer(MODEL, boom)
    monkeypatch.setenv("MEMKRAFT_HERMES_RECALL_RERANK", MODEL)
    try:
        files = _files(p.prefetch("턴테이블 바늘 링크 참고할 거 있는지 봐바", session_id="s1"))
    finally:
        recall_rerank.set_scorer(MODEL, None)
    assert "live-notes/c-turntable.md" in files and len(files) == 3


def test_unloadable_model_is_a_noop():
    hits = [{"file": "x.md", "snippet": "a"}]
    recall_rerank.set_scorer("missing/model", None)
    assert recall_rerank.rerank_hits("q", hits, "missing/model") is hits
    assert recall_rerank.rerank_hits("q", hits, "") is hits


# --- one process, several profiles -------------------------------------------

QUERY = "턴테이블 바늘 링크 참고할 거 있는지 봐바"
RERANKED = ["live-notes/c-turntable.md"]


@pytest.fixture
def fake_model(monkeypatch):
    monkeypatch.delenv("MEMKRAFT_HERMES_RECALL_RERANK", raising=False)
    monkeypatch.setitem(recall_rerank._SCORERS, MODEL, _fake)


def _profile(tmp_path, monkeypatch, name, settings=None, platform="telegram"):
    """A provider whose store and settings live in its own profile home."""
    home = tmp_path / "root" / "profiles" / name
    notes = home / "memkraft" / "live-notes"
    notes.mkdir(parents=True)
    if settings is not None:
        text = settings if isinstance(settings, str) else json.dumps(settings)
        (home / recall_rerank.SETTINGS_FILE).write_text(text, encoding="utf-8")
    monkeypatch.delenv("MEMKRAFT_DIR", raising=False)
    monkeypatch.setenv("MEMKRAFT_INSTALL_CHECK", "off")
    monkeypatch.setenv("MEMKRAFT_HERMES_DEV_EXPERIENCE", "off")
    (notes / "a-link1.md").write_text("링크 참고 검토: 링크 참고할 거 있는지 봐바 했던 X 글 검토, 슬롭 디자인 팁.\n", encoding="utf-8")
    (notes / "b-link2.md").write_text("링크 참고 검토: 링크 참고할 거 있는지 봐바 했던 블로그 검토, 글쓰기 팁.\n", encoding="utf-8")
    (notes / "c-turntable.md").write_text("형 턴테이블 링크 참고: AT-LP60XBT, 교체 바늘은 ATN3600L 계열이야.\n", encoding="utf-8")
    p = MemKraftMemoryProvider()
    p.initialize("s-" + name, hermes_home=str(home), platform=platform)
    return p, home


def test_profile_file_turns_it_on_for_that_profile_only(tmp_path, monkeypatch, fake_model):
    zeon, _ = _profile(tmp_path, monkeypatch, "zeon", {"rerank": MODEL})
    others = [_profile(tmp_path, monkeypatch, name)[0] for name in ("sion", "mion", "sano", "raon", "kara")]
    got = {}

    def run(index, provider):
        got[index] = _files(provider.prefetch(QUERY, session_id="t"))

    threads = [threading.Thread(target=run, args=item) for item in enumerate([zeon, *others])]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert got[0] == RERANKED
    assert all(len(got[index]) == 3 for index in range(1, 6))


def test_profile_file_can_opt_out_of_the_environment(tmp_path, monkeypatch, fake_model):
    monkeypatch.setenv("MEMKRAFT_HERMES_RECALL_RERANK", MODEL)
    on, _ = _profile(tmp_path, monkeypatch, "zeon")
    off, _ = _profile(tmp_path, monkeypatch, "sion", {"rerank": "off"})
    broken, _ = _profile(tmp_path, monkeypatch, "mion", "{not json")
    assert _files(on.prefetch(QUERY)) == RERANKED
    assert len(_files(off.prefetch(QUERY))) == 3
    assert len(_files(broken.prefetch(QUERY))) == 3


def test_platforms_keep_one_shot_runs_from_loading_the_model(tmp_path, monkeypatch, fake_model):
    warmed = []
    monkeypatch.setattr(recall_rerank, "warm", lambda model=None: warmed.append(model))
    settings = {"rerank": MODEL, "platforms": ["telegram"]}
    chat, _ = _profile(tmp_path, monkeypatch, "zeon", settings)
    cli, _ = _profile(tmp_path, monkeypatch, "zeon-cli", settings, platform="cli")
    assert warmed == [MODEL, ""]
    assert _files(chat.prefetch(QUERY)) == RERANKED
    assert len(_files(cli.prefetch(QUERY))) == 3


def test_turn_during_model_load_uses_lexical_order_without_waiting(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMKRAFT_HERMES_RECALL_RERANK", raising=False)
    slow = "test/slow-model"
    release = threading.Event()
    loads = []

    def load(model):
        loads.append(model)
        release.wait(10)
        return _fake

    monkeypatch.setattr(recall_rerank, "_load_cross_encoder", load)
    try:
        p, _ = _profile(tmp_path, monkeypatch, "zeon", {"rerank": slow})
        started = time.monotonic()
        assert len(_files(p.prefetch(QUERY, session_id="a"))) == 3
        assert time.monotonic() - started < 5
        release.set()
        deadline = time.monotonic() + 5
        while slow not in recall_rerank._SCORERS and time.monotonic() < deadline:
            time.sleep(0.01)
        assert _files(p.prefetch(QUERY, session_id="b")) == RERANKED
        assert loads == [slow]
    finally:
        release.set()
        recall_rerank._SCORERS.pop(slow, None)


def test_scoring_is_serialized_and_a_blocked_turn_falls_back(monkeypatch):
    hits = [{"snippet": "a"}, {"snippet": "바늘"}]
    monkeypatch.setitem(recall_rerank._SCORERS, MODEL, _fake)
    with recall_rerank._SCORE_LOCK:
        assert recall_rerank.rerank("q", hits, MODEL, 0.1, wait_s=0.05) == (hits, "busy")
    assert recall_rerank.rerank("q", hits, MODEL, 0.1) == ([hits[1]], "ok")


def test_failed_load_keeps_the_lexical_lines(tmp_path, monkeypatch, fake_model):
    plain, _ = _profile(tmp_path, monkeypatch, "sion")
    failed, home = _profile(tmp_path, monkeypatch, "zeon", {"rerank": MODEL, "stats": True})
    monkeypatch.setitem(recall_rerank._SCORERS, MODEL, None)
    assert _files(failed.prefetch(QUERY)) == _files(plain.prefetch(QUERY))
    rows = (home / recall_rerank.STATS_FILE).read_text(encoding="utf-8").splitlines()
    assert json.loads(rows[-1])["outcome"] == "load_failed"


def test_stats_hold_numbers_and_never_text(tmp_path, monkeypatch, fake_model):
    p, home = _profile(tmp_path, monkeypatch, "zeon", {"rerank": MODEL, "stats": True})
    quiet, quiet_home = _profile(tmp_path, monkeypatch, "sion", {"rerank": MODEL})
    p.prefetch(QUERY)
    quiet.prefetch(QUERY)
    raw = (home / recall_rerank.STATS_FILE).read_text(encoding="utf-8")
    row = json.loads(raw)
    assert (row["lines"], row["outcome"], row["platform"]) == (1, "ok", "telegram")
    assert isinstance(row["ms"], int) and "턴테이블" not in raw and set(row) == {"ts", "ms", "lines", "outcome", "platform"}
    assert not (quiet_home / recall_rerank.STATS_FILE).exists()


@pytest.mark.parametrize("old_library", [False, True])
def test_loader_uses_half_precision_and_still_loads_on_old_libraries(monkeypatch, old_library):
    import sys
    import types

    calls, freed = [], []

    class CrossEncoder:
        def __init__(self, model, **options):
            calls.append(options)
            if old_library and set(options) - {"device", "max_length"}:
                raise TypeError("unexpected keyword argument")

        def predict(self, pairs, **_):
            return [0.5 for _ in pairs]

    torch = types.SimpleNamespace(
        float16="float16", cuda=types.SimpleNamespace(is_available=lambda: False),
        backends=types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: True)),
        mps=types.SimpleNamespace(empty_cache=lambda: freed.append(1)))
    monkeypatch.delenv("MEMKRAFT_HERMES_RECALL_RERANK_DEVICE", raising=False)
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "sentence_transformers", types.SimpleNamespace(CrossEncoder=CrossEncoder))
    score = recall_rerank._load_cross_encoder("m")
    assert score("q", ["a", "b"]) == [0.5, 0.5]
    assert calls[0] == {"device": "mps", "max_length": 320, "local_files_only": True,
                        "model_kwargs": {"dtype": "float16"}}
    assert calls[-1] == ({"device": "mps", "max_length": 320} if old_library else calls[0])
    assert freed == [1]


def test_slow_scoring_answers_with_the_lexical_lines_in_time(tmp_path, monkeypatch, fake_model):
    release = threading.Event()

    def slow(query, texts):
        release.wait(10)
        return _fake(query, texts)

    plain, _ = _profile(tmp_path, monkeypatch, "sion")
    p, home = _profile(tmp_path, monkeypatch, "zeon", {"rerank": MODEL, "stats": True})
    p.prefetch(QUERY, session_id="warm-index")
    monkeypatch.setitem(recall_rerank._SCORERS, MODEL, slow)
    monkeypatch.setattr(recall_rerank, "RECALL_DEADLINE_S", 0.3)
    try:
        started = time.monotonic()
        assert _files(p.prefetch(QUERY, session_id="a")) == _files(plain.prefetch(QUERY))
        # The abandoned call still owns the model, so the next turn is "busy".
        assert len(_files(p.prefetch(QUERY, session_id="b"))) == 3
        assert time.monotonic() - started < 5
    finally:
        release.set()
    assert recall_rerank._SCORE_LOCK.acquire(timeout=5)
    recall_rerank._SCORE_LOCK.release()
    monkeypatch.setattr(recall_rerank, "RECALL_DEADLINE_S", 5.0)
    assert _files(p.prefetch(QUERY, session_id="c")) == RERANKED
    rows = (home / recall_rerank.STATS_FILE).read_text(encoding="utf-8").splitlines()
    assert [json.loads(row)["outcome"] for row in rows] == ["ok", "slow", "busy", "ok"]
