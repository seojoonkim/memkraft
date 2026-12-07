"""Week-old status lines in recall carry a re-check hint.

A recalled line such as "[진행 중] …", "아직 안 불려" or "approval pending" was
true only on the day it was recorded.  Shown later with just a date, the model
repeats it as a current fact (the classic "vendor approval still pending a
week after it cleared" failure).  Such lines get a re-check tag; fresh status
lines and plain facts do not.
"""
from datetime import datetime, timedelta

import pytest

pytest.importorskip("agent.memory_provider")

from memkraft import MemKraft
from memkraft.hermes_provider import (
    STALE_STATUS_TAG,
    MemKraftMemoryProvider,
    _stale_status,
)


def _provider(base):
    provider = MemKraftMemoryProvider()
    provider._store = MemKraft(base_dir=str(base))
    return provider


def _turn(notes, name, day, text):
    (notes / name).write_text(
        "## Completed turn\n\nRecorded: **{}**\n\n{}\n".format(day, text), encoding="utf-8")


def _line(out, needle):
    return next(line for line in out.splitlines() if needle in line)


def test_old_status_line_gets_recheck_tag_but_fresh_and_plain_lines_do_not(tmp_path):
    base = tmp_path / "memory"
    MemKraft(base_dir=str(base))
    notes = base / "live-notes"
    notes.mkdir(parents=True, exist_ok=True)
    old = (datetime.now() - timedelta(days=20)).strftime("%Y-%m-%d")
    new = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    _turn(notes, "old-status.md", old,
          "Assistant: the quillmoth vendor approval is still pending on their side.")
    _turn(notes, "new-status.md", new,
          "Assistant: the quillmoth invoice upload is pending review today.")
    _turn(notes, "old-fact.md", old,
          "Assistant: the quillmoth vendor contact is Dana in procurement.")
    out = _provider(base).prefetch("quillmoth vendor approval pending")
    assert STALE_STATUS_TAG in _line(out, "approval is still pending")
    assert STALE_STATUS_TAG not in _line(out, "invoice upload")
    assert STALE_STATUS_TAG not in _line(out, "contact is Dana")


def test_korean_status_markers_and_age_threshold():
    today = datetime(2026, 12, 8)
    assert _stale_status("2026-11-30", "페이블 5.5가 아직 안 불려.", today)
    assert _stale_status("2026-11-20", "- [진행 중] 재시작 뒤 실측 남음", today)
    assert _stale_status("2026-11-20", "카드는 형 결정 대기로 올려뒀어", today)
    assert not _stale_status("2026-12-05", "페이블 5.5가 아직 안 불려.", today)
    assert not _stale_status("2026-11-20", "형 기본 호칭은 형이야.", today)
    assert not _stale_status("", "- [진행 중] 날짜 없음", today)
