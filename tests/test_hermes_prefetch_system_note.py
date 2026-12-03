"""Harness system notes stored inside a user turn must not be recalled as live directives.

Hermes prepends notes such as "[System note: The previous turn was interrupted
by a gateway restart ... do NOT re-execute ...]" to the next user message.
MemKraft stores that turn verbatim; recalled weeks later the note reads like a
current system instruction.  It is demoted to last-resort recall like other
prompt preambles.
"""
import pytest

pytest.importorskip("agent.memory_provider")

from memkraft import MemKraft
from memkraft.hermes_provider import MemKraftMemoryProvider, _is_cron_boilerplate


def _provider(base):
    provider = MemKraftMemoryProvider()
    provider._store = MemKraft(base_dir=str(base))
    return provider


def test_system_note_turn_is_not_recalled_when_real_notes_exist(tmp_path):
    base = tmp_path / "memory"
    MemKraft(base_dir=str(base))
    notes = base / "live-notes"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "interrupted.md").write_text(
        "## Completed turn\n\nUser: [System note: The previous turn was interrupted by a "
        "gateway restart; the gateway is now back online. Do NOT re-execute it.] "
        "check the quillmoth deploy status\n",
        encoding="utf-8",
    )
    (notes / "fact.md").write_text(
        "## Completed turn\n\nThe quillmoth deploy status is green since Tuesday and "
        "runs from the release branch.\n",
        encoding="utf-8",
    )
    out = _provider(base).prefetch("quillmoth deploy status")
    assert "green since Tuesday" in out
    assert "[System note:" not in out


@pytest.mark.parametrize(
    "text, expected",
    [
        ("User: [System note: Your previous turn in this session was interrupted", True),
        ("[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted", True),
        ("<memory-context> recalled", True),
        ("the system note about billing was wrong", False),
        ("형이 시스템 노트 정리해 달라고 했어", False),
    ],
)
def test_system_note_detection(text, expected):
    assert _is_cron_boilerplate(text) is expected
