"""Notes already in the live conversation stay known when Hermes rebuilds the agent.

Hermes drops an idle agent after an hour, so the next turn gets a new provider
whose in-memory "already sent" list is empty while the conversation, and every
note in it, is still replayed from ``state.db``.
"""
from __future__ import annotations

import sqlite3

import pytest

pytest.importorskip("agent.memory_provider")

from memkraft.hermes_provider import MemKraftMemoryProvider  # noqa: E402

QUERY = "QuillHeron rollout note"


def _state_db(home):
    con = sqlite3.connect(str(home / "state.db"))
    con.execute("create table if not exists messages (id integer primary key, session_id text, role text,"
                " content text, api_content text, active integer not null default 1)")
    return con


def _sent(home, session_id, recall):
    """Store a turn the way Hermes does: clean text plus the exact sent text."""
    con = _state_db(home)
    con.execute("insert into messages (session_id, role, content, api_content) values (?, 'user', ?, ?)",
                (session_id, QUERY, QUERY + "\n\n<memory-context>\n" + recall + "\n</memory-context>"))
    con.commit()
    con.close()


def _provider(home, session_id="chat"):
    provider = MemKraftMemoryProvider()
    provider.initialize(session_id, hermes_home=str(home), platform="telegram")
    return provider


def _notes(provider, count=8):
    for n in range(count):
        provider.sync_turn("QuillHeron rollout note {} is region-{}.".format(n, n), "Noted.",
                           session_id="note-{}".format(n))


def _lines(recall):
    return {line for line in recall.splitlines() if line.startswith("- ")}


def test_rebuilt_agent_does_not_resend_notes_still_in_the_conversation(tmp_path):
    first_agent = _provider(tmp_path)
    _notes(first_agent)
    first = first_agent.prefetch(QUERY)
    _sent(tmp_path, "chat", first)

    second = _provider(tmp_path).prefetch(QUERY)

    assert _lines(first) and _lines(second)
    assert not _lines(first) & _lines(second)


def test_slow_recall_that_was_delivered_is_not_resent(tmp_path, monkeypatch):
    from memkraft import hermes_provider as hp

    monkeypatch.setattr(hp, "_DELIVERED_MAX_PREFETCH_S", -1.0)  # every recall counts as slow
    provider = _provider(tmp_path)
    _notes(provider)
    first = provider.prefetch(QUERY)
    _sent(tmp_path, "chat", first)

    assert not _lines(first) & _lines(provider.prefetch(QUERY))


def test_note_archived_by_compression_can_be_recalled_again(tmp_path):
    first_agent = _provider(tmp_path)
    first_agent.sync_turn("Deploy target for OrchidWren is staging-ap.", "Noted.", session_id="old")
    first = first_agent.prefetch("OrchidWren deploy target")
    _sent(tmp_path, "chat", first)
    assert "staging-ap" not in _provider(tmp_path).prefetch("OrchidWren deploy target")

    con = _state_db(tmp_path)
    con.execute("update messages set active = 0")
    con.commit()
    con.close()

    assert "staging-ap" in _provider(tmp_path).prefetch("OrchidWren deploy target")


def test_notes_sent_in_another_session_do_not_count(tmp_path):
    agent = _provider(tmp_path)
    agent.sync_turn("Deploy target for OrchidWren is staging-ap.", "Noted.", session_id="old")
    _sent(tmp_path, "chat", agent.prefetch("OrchidWren deploy target"))

    assert "staging-ap" in _provider(tmp_path, "cron_1").prefetch("OrchidWren deploy target")


@pytest.mark.parametrize("state", ["missing", "not a database", "old schema"])
def test_unreadable_state_db_keeps_in_memory_tracking(tmp_path, state):
    path = tmp_path / "state.db"
    if state == "not a database":
        path.write_text("plain text, not sqlite" * 100, encoding="utf-8")
    elif state == "old schema":
        con = sqlite3.connect(str(path))
        con.execute("create table messages (id integer primary key, session_id text, role text, content text)")
        con.commit()
        con.close()
    provider = _provider(tmp_path)
    _notes(provider)

    first, second = provider.prefetch(QUERY), provider.prefetch(QUERY)

    assert _lines(first) and _lines(second)
    assert not _lines(first) & _lines(second)
    assert path.exists() is (state != "missing")
