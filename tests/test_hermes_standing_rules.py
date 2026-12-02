"""Standing rules the owner states mid-session must reach every later compaction.

Replay over 30 days of the five profiles' state.db: of 17 standing rules
("앞으로 …해", "…하지 마") stated in sessions that were later compacted, 12 made
it into the first summary after them but only 1 was still in the latest one
(median 105 later compactions).  Each re-summary drops a little more.
"""
import pytest

pytest.importorskip("agent.memory_provider")

from memkraft.hermes_provider import MemKraftMemoryProvider, _standing_rule_clauses


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.delenv("MEMKRAFT_DIR", raising=False)
    monkeypatch.setenv("MEMKRAFT_OWNER_DIR", str(tmp_path / "owner"))


def _provider(tmp_path, sid="s1"):
    p = MemKraftMemoryProvider()
    p.initialize(sid, hermes_home=str(tmp_path / "home"))
    return p


def test_rule_from_first_region_survives_second_compaction(tmp_path):
    p = _provider(tmp_path)
    first = [
        {"role": "user", "content": "이거 배경 색칠하지 마"},
        {"role": "assistant", "content": "알겠어."},
        {"role": "user", "content": "앞으로 모든 작업 후에 레이아웃 충돌이 있는지 검수하는 과정을 꼭 넣어"},
    ]
    block1 = p.on_pre_compress(first)
    assert "배경 색칠하지 마" in block1
    assert "레이아웃 충돌" in block1
    # The second region no longer contains those user messages.
    second = [{"role": "user", "content": "[CONTEXT COMPACTION — REFERENCE ONLY] summary"},
              {"role": "user", "content": "표 하나 더 만들어줘"}]
    block2 = p.on_pre_compress(second)
    assert "배경 색칠하지 마" in block2
    assert "레이아웃 충돌" in block2


def test_questions_chatter_and_synthetic_rows_are_not_rules(tmp_path):
    p = _provider(tmp_path)
    msgs = [
        {"role": "user", "content": "이런 실험은 윤리문제를 벗어나는 것처럼 보이는데, 앞으로도 그럴까"},
        {"role": "user", "content": "[IMPORTANT: You are running as a scheduled cron job. 절대 send_message 쓰지 마]"},
        {"role": "assistant", "content": "앞으로 항상 이렇게 할게"},
        {"role": "user", "content": "오늘 날씨 어때"},
    ]
    assert p.on_pre_compress(msgs) == ""


def test_rules_are_per_session(tmp_path):
    p = _provider(tmp_path)
    p.on_pre_compress([{"role": "user", "content": "vooy 얘기는 하지마"}])
    p.on_session_switch("s2", parent_session_id="", reset=True)
    assert "vooy" not in p.on_pre_compress([{"role": "user", "content": "새 일 하자"}])


def test_compression_child_session_keeps_parent_rules(tmp_path):
    p = _provider(tmp_path)
    p.on_pre_compress([{"role": "user", "content": "줄바꿈을 너무 의미없이 많이하지마"}])
    p.on_session_switch("s1-child", parent_session_id="s1")
    assert "줄바꿈" in p.on_pre_compress([{"role": "user", "content": "계속"}])


def test_rules_survive_a_provider_restart(tmp_path):
    p = _provider(tmp_path)
    p.on_pre_compress([{"role": "user", "content": "박스 윗줄에 선 칠하지 마"}])
    again = _provider(tmp_path)  # gateway restarted, same session resumed
    assert "윗줄에 선" in again.on_pre_compress([{"role": "user", "content": "계속"}])


def test_block_is_bounded(tmp_path):
    p = _provider(tmp_path)
    msgs = [{"role": "user", "content": "앞으로 규칙 {} 번은 꼭 지켜".format(i) * 3} for i in range(200)]
    block = p.on_pre_compress(msgs)
    assert len(block) <= 2400


@pytest.mark.parametrize("text,expected", [
    ("앞으로 토끼굴 글 출력할때 늘 기억해", True),
    ("박스 윗줄에 선 칠하지 마", True),
    ("앞으로 모든 작업 후에 레이아웃 충돌이 있는지, 보기 좋은지 검수하는 과정을 꼭 넣어.,", True),
    ("영상의 시작과 끝은 항상 cz가 빨간 화면 보면서 깨는것으로 루핑되게하자", True),
    ("Do NOT re-run tool calls whose results already appear in the history", False),
    ("일단 11은 19p 앞으로 옮기자", False),
    ("앞으로 벌어질 일들에 대한 상상을 더욱 빠르게 해야한다고 하자", False),
    ("왜 매번 자주 풀리잖아?", False),
])
def test_clause_detector(text, expected):
    assert bool(_standing_rule_clauses(text)) is expected
