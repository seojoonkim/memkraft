"""Keep a group chat's recall on that chat.

One profile serves several Telegram chats (the owner's DM plus a dozen topic
groups), and every completed turn lands in one store.  Recall matched on
shared words alone, so a short group message such as "좀 더 추상적으로" pulled
turns from unrelated groups and from the owner's private DM.  In a group the
notes written in that same chat go first, notes from other chats follow, and
notes from a private DM go last, so they only fill slots nothing else can.

Which chat an artifact came from is read from its provenance (``chat_id`` /
``chat_type``, written since this change).  Older artifacts only carry a
``session_id``; Hermes' own session table (``<hermes_home>/state.db``) maps it
to a chat, read-only.  Notes with no known chat (cron runs, rules, facts) keep
their rank between same-chat and other-chat notes.  A note whose chat is known
but not its type, or whose session cannot be looked up right now, may be from
the DM, so it is ranked last with the DM notes.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

GROUP_TYPES = frozenset({"group", "supergroup", "channel", "forum"})
DM_TYPES = frozenset({"dm", "private", "direct"})

_Chat = Tuple[str, str]  # (chat_id, chat_type); ("", "") when unknown
_SESSION_CACHE_TTL_S = 300.0
_SESSION_RETRY_S = 30.0
_UNREADABLE: _Chat = ("?", "")  # session table could not be read; never cached


def is_group(chat_type: str) -> bool:
    return (chat_type or "").strip().lower() in GROUP_TYPES


class ChatIndex:
    """Map artifacts to the chat they were written in."""

    def __init__(self, base_dir: Path, hermes_home: Optional[Path]) -> None:
        self._base = Path(base_dir)
        self._state_db = Path(hermes_home) / "state.db" if hermes_home else None
        self._artifact: Dict[str, _Chat] = {}
        self._sessions: Dict[str, str] = {}  # session id -> chat id
        self._types: Dict[str, str] = {}  # chat id -> chat type
        self._parents: Dict[str, str] = {}
        self._reload_at = 0.0
        self._readable = True
        self._lock = threading.Lock()

    def _load_sessions(self) -> bool:
        """Refresh the session table; False while it cannot be read."""
        now = time.monotonic()
        if now < self._reload_at:
            return self._readable
        self._reload_at = now + _SESSION_CACHE_TTL_S
        self._readable = True
        if self._state_db is None or not self._state_db.is_file():
            return True
        try:
            con = sqlite3.connect("file:{}?mode=ro".format(self._state_db), uri=True, timeout=1.0)
            try:
                rows = con.execute(
                    "select id, chat_id, chat_type, parent_session_id from sessions").fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            self._reload_at = now + _SESSION_RETRY_S
            self._readable = False
            return False
        sessions: Dict[str, str] = {}
        types: Dict[str, str] = {}
        parents: Dict[str, str] = {}
        for sid, chat_id, chat_type, parent in rows:
            if chat_id:
                cid = str(chat_id)
                sessions[str(sid)] = cid
                # One chat can carry both labels; a DM label always wins.
                if types.get(cid) not in DM_TYPES:
                    types[cid] = str(chat_type or "").lower() or types.get(cid, "")
            if parent:
                parents[str(sid)] = str(parent)
        self._sessions, self._types, self._parents = sessions, types, parents
        return True

    def _session_chat(self, session_id: str) -> _Chat:
        # Compression children and subagents inherit the chat of their root.
        seen = 0
        while session_id and seen < 32:
            cid = self._sessions.get(session_id)
            if cid:
                return (cid, self._types.get(cid, ""))
            session_id = self._parents.get(session_id, "")
            seen += 1
        return ("", "")

    def chat_of(self, rel: str) -> _Chat:
        if not (rel.startswith("artifacts/") and rel.endswith(".md")):
            return ("", "")
        with self._lock:
            cached = self._artifact.get(rel)
            if cached is not None:
                return cached
            try:
                record = json.loads((self._base / (rel[:-3] + ".json")).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                record = {}
            prov = record.get("provenance") or {}
            chat: _Chat = ("", "")
            readable = True
            if prov.get("chat_id"):
                cid, ctype = str(prov["chat_id"]), str(prov.get("chat_type") or "").lower()
                if not ctype:
                    readable = self._load_sessions()
                    ctype = self._types.get(cid, "")
                chat = (cid, ctype)
            elif prov.get("session_id"):
                readable = self._load_sessions()
                chat = self._session_chat(str(prov["session_id"]))
                if not readable and not chat[0]:
                    chat = _UNREADABLE
            if readable:
                self._artifact[rel] = chat
            return chat


def scope_rank(hits: List[Dict[str, Any]], chat_id: str, index: ChatIndex) -> List[Dict[str, Any]]:
    """Stable reorder: same chat, no chat, other group, private DM or untyped chat."""
    buckets: Tuple[List[Dict[str, Any]], ...] = ([], [], [], [])
    for hit in hits:
        cid, ctype = index.chat_of(str(hit.get("file") or ""))
        if not cid:
            buckets[1].append(hit)
        elif cid == chat_id:
            buckets[0].append(hit)
        elif not ctype or ctype in DM_TYPES:
            buckets[3].append(hit)
        else:
            buckets[2].append(hit)
    return [hit for bucket in buckets for hit in bucket]
