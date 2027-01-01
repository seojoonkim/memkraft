"""Recall in a group chat keeps to that chat; private-DM notes go last."""
import json
import sqlite3

import pytest

pytest.importorskip("agent.memory_provider")

from memkraft.hermes_provider import MemKraftMemoryProvider
from memkraft.recall_scope import ChatIndex, scope_rank


def _artifact(base, name, prov):
    d = base / "artifacts"
    d.mkdir(parents=True, exist_ok=True)
    (d / (name + ".md")).write_text("x", encoding="utf-8")
    (d / (name + ".json")).write_text(json.dumps({"provenance": prov}), encoding="utf-8")
    return "artifacts/%s.md" % name


def _state_db(home, rows):
    con = sqlite3.connect(str(home / "state.db"))
    con.execute("create table sessions (id text, chat_id text, chat_type text, parent_session_id text)")
    con.executemany("insert into sessions values (?,?,?,?)", rows)
    con.commit()
    con.close()


def test_scope_rank_orders_same_chat_unknown_other_group_then_dm(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    _state_db(home, [("s-dm", "111", "dm", None), ("s-g1", "-1", "group", None),
                     ("s-g2", "-2", "group", None), ("s-g1-child", None, None, "s-g1")])
    base = tmp_path / "store"
    dm = _artifact(base, "dm", {"session_id": "s-dm"})
    other = _artifact(base, "other", {"session_id": "s-g2"})
    mine_old = _artifact(base, "mine_old", {"session_id": "s-g1-child"})  # via parent lineage
    mine_new = _artifact(base, "mine_new", {"session_id": "x", "chat_id": "-1", "chat_type": "group"})
    hits = [{"file": f} for f in (dm, other, "facts/rule.md", mine_old, mine_new)]
    out = [h["file"] for h in scope_rank(hits, "-1", ChatIndex(base, home))]
    assert out == [mine_old, mine_new, "facts/rule.md", other, dm]


def test_dm_note_without_a_chat_type_still_goes_last(tmp_path):
    # Artifacts written before 4.5.5 can hold a chat id but no chat type.
    home = tmp_path / "home"
    home.mkdir()
    _state_db(home, [("s-dm", "111", "dm", None), ("s-dm2", "111", "group", None)])
    base = tmp_path / "store"
    typed_by_id = _artifact(base, "dm_untyped", {"session_id": "gone", "chat_id": "111"})
    mislabelled = _artifact(base, "dm_mislabelled", {"session_id": "s-dm2"})
    unknown_type = _artifact(base, "no_type", {"session_id": "gone", "chat_id": "999"})
    other = _artifact(base, "other", {"chat_id": "-2", "chat_type": "group"})
    hits = [{"file": f} for f in (typed_by_id, mislabelled, unknown_type, other)]
    out = [h["file"] for h in scope_rank(hits, "-1", ChatIndex(base, home))]
    assert out == [other, typed_by_id, mislabelled, unknown_type]


def test_failed_session_read_is_not_remembered(tmp_path, monkeypatch):
    from memkraft import recall_scope

    home = tmp_path / "home"
    home.mkdir()
    _state_db(home, [("s-dm", "111", "dm", None)])
    base = tmp_path / "store"
    dm = _artifact(base, "dm", {"session_id": "s-dm"})
    other = _artifact(base, "other", {"chat_id": "-2", "chat_type": "group"})
    hits = [{"file": dm}, {"file": other}]
    clock = [1000.0]
    monkeypatch.setattr(recall_scope.time, "monotonic", lambda: clock[0])
    connect, calls = sqlite3.connect, []

    def locked(*args, **kwargs):
        calls.append(1)
        raise sqlite3.OperationalError("database is locked")

    index = ChatIndex(base, home)
    monkeypatch.setattr(recall_scope.sqlite3, "connect", locked)
    for _ in range(2):  # meanwhile the note may be private, so it is not put first
        assert [h["file"] for h in scope_rank(hits, "-1", index)] == [other, dm]
    assert len(calls) == 1  # a locked database is not retried for every note
    monkeypatch.setattr(recall_scope.sqlite3, "connect", connect)
    clock[0] += 31
    assert [h["file"] for h in scope_rank(hits, "-1", index)] == [other, dm]


class _Store:
    def __init__(self, base, hits):
        self.base_dir = str(base)
        self._hits = hits
        self.calls = []

    def search(self, query, top_k=5):
        self.calls.append(top_k)
        return list(self._hits[:top_k])

    def development_inject_for_task(self, *a, **k):
        return ""


def _provider(tmp_path, chat_id, chat_type):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    _state_db(home, [("s-dm", "111", "dm", None), ("s-g2", "-2", "group", None)])
    base = tmp_path / "store"
    hits = []
    for i in range(5):
        hits.append({"file": _artifact(base, "dm%d" % i, {"session_id": "s-dm"}),
                     "snippet": "private dm note %d about the logo" % i, "score": 9 - i})
    for i in range(5):
        hits.append({"file": _artifact(base, "g%d" % i, {"chat_id": "-1", "chat_type": "group"}),
                     "snippet": "this group's own note %d about the logo" % i, "score": 3 - i * 0.1})
    p = MemKraftMemoryProvider()
    p._store = _Store(base, hits)
    p._hermes_home = home
    p._chat_id, p._chat_type = chat_id, chat_type
    return p


def test_group_prefetch_prefers_its_own_chat_over_private_dm(tmp_path):
    p = _provider(tmp_path, "-1", "group")
    text = p.prefetch("logo 좀 더 추상적으로", session_id="s")
    lines = [l for l in text.splitlines() if l.startswith("- ")]
    assert lines and all("this group's own note" in l for l in lines)


def test_group_prefetch_keeps_its_scope_when_the_reranker_gives_up(tmp_path, monkeypatch):
    from memkraft import recall_rerank

    monkeypatch.setattr(recall_rerank, "settings_for",
                        lambda *a, **k: recall_rerank.Settings("some-model", 0.0))
    monkeypatch.setattr(recall_rerank, "rerank", lambda query, hits, *a, **k: (hits, "timeout"))
    p = _provider(tmp_path, "-1", "group")
    text = p.prefetch("logo 좀 더 추상적으로", session_id="s")
    lines = [l for l in text.splitlines() if l.startswith("- ")]
    assert lines and all("this group's own note" in l for l in lines)


def test_dm_prefetch_is_unchanged(tmp_path):
    p = _provider(tmp_path, "111", "dm")
    text = p.prefetch("logo 좀 더 추상적으로", session_id="s")
    assert "private dm note 0" in text


def test_new_turn_artifact_records_its_chat(tmp_path):
    p = _provider(tmp_path, "-1", "group")
    seen = {}

    class _W:
        base_dir = str(tmp_path / "store")
        live_notes_dir = tmp_path / "store" / "live-notes"

        def persist_artifact(self, content, provenance=None, source=""):
            seen.update(provenance or {})

        def extract(self, *a, **k):
            return None

        def __getattr__(self, name):
            return lambda *a, **k: None

    p._store = _W()
    p.sync_turn("안녕", "응", session_id="s-new")
    assert seen.get("chat_id") == "-1" and seen.get("chat_type") == "group"
