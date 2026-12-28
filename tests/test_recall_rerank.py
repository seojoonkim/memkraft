"""Optional cross-encoder rerank must decide which recall notes reach prefetch.

Live replay (70 Zeon queries): 57% of injected recall lines were unrelated to
the turn and the lexical score could not separate them.  With a reranker
configured, prefetch must show the notes the reranker scores relevant, in its
order, and drop the ones under the floor; without one, nothing changes.
"""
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
