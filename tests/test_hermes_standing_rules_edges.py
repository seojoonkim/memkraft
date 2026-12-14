"""Edge cases that the standing-rule and stale-status tests left unpinned.

A diff-scoped mutation run over the three merged hermes_provider changes
(standing rules, stale status tags) found 26 of 49 single-token mutants that
every existing test still passed — among them an assistant sentence being
stored as an owner rule, a cron prompt without a leading bracket being
harvested, and multimodal (list) content crashing compaction.  Each test here
fails on one or more of those mutants.
"""
from datetime import datetime

import pytest

pytest.importorskip("agent.memory_provider")

from memkraft.hermes_provider import (
    MemKraftMemoryProvider,
    _STANDING_RULE_MAX,
    _stale_status,
    _standing_rule_clauses,
)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.delenv("MEMKRAFT_DIR", raising=False)
    monkeypatch.setenv("MEMKRAFT_OWNER_DIR", str(tmp_path / "owner"))


def _provider(tmp_path, sid="s1"):
    p = MemKraftMemoryProvider()
    p.initialize(sid, hermes_home=str(tmp_path / "home"))
    return p


# --- whose words become a rule -------------------------------------------

def test_assistant_sentence_is_never_an_owner_rule(tmp_path):
    p = _provider(tmp_path)
    text = "앞으로 이 파일은 수정하지 마"
    assert _standing_rule_clauses(text)  # it would be a rule from the owner
    assert p.on_pre_compress([{"role": "assistant", "content": text}]) == ""


def test_cron_prompt_without_leading_bracket_is_not_harvested(tmp_path):
    p = _provider(tmp_path)
    prompt = ("Daily report job. You are running as a scheduled cron job.\n"
              "보고서에 로그는 절대 넣지 마")
    assert _standing_rule_clauses(prompt)
    assert p.on_pre_compress([{"role": "user", "content": prompt}]) == ""


def test_multimodal_list_content_is_skipped_without_crashing(tmp_path):
    p = _provider(tmp_path)
    assert _standing_rule_clauses("배경 칠하지 마")
    msgs = [{"role": "user", "content": [{"type": "text", "text": "배경 칠하지 마"}]},
            {"role": "user", "content": "박스 윗줄에 선 칠하지 마"}]
    block = p.on_pre_compress(msgs)
    assert "윗줄에 선" in block
    assert "배경 칠하지" not in block


def test_message_size_limit_is_inclusive_at_4000_chars(tmp_path):
    p = _provider(tmp_path)
    rule = "그 색은 쓰지 마"
    at_limit = "가" * (4000 - len(rule) - 1) + "\n" + rule
    over = "나" * (4001 - len("이 폰트는 쓰지 마") - 1) + "\n이 폰트는 쓰지 마"
    assert len(at_limit) == 4000 and len(over) == 4001
    block = p.on_pre_compress([{"role": "user", "content": at_limit},
                               {"role": "user", "content": over}])
    assert rule in block
    assert "폰트" not in block


# --- clause length bounds --------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("그거하지 마", True),          # 6 chars: lower bound is inclusive
    ("거하지 마", False),           # 5 chars
    ("가" * 196 + "하지 마", True),  # 200 chars: upper bound is inclusive
    ("가" * 197 + "하지 마", False),  # 201 chars
])
def test_clause_length_bounds(text, expected):
    assert bool(_standing_rule_clauses(text)) is expected


# --- how many rules and sessions are kept ---------------------------------

def test_only_the_latest_rules_are_kept(tmp_path):
    p = _provider(tmp_path)
    n = _STANDING_RULE_MAX + 1
    msgs = [{"role": "user", "content": "앞으로 규칙{:02d}번은 꼭 지켜".format(i)} for i in range(n)]
    block = p.on_pre_compress(msgs)
    assert "규칙00번" not in block
    for i in range(1, n):
        assert "규칙{:02d}번".format(i) in block
    # Stated order is preserved in the block.
    positions = [block.index("규칙{:02d}번".format(i)) for i in range(1, n)]
    assert positions == sorted(positions)
    assert _STANDING_RULE_MAX == 12


def test_session_store_keeps_exactly_the_cap(tmp_path):
    p = _provider(tmp_path)
    cap = MemKraftMemoryProvider._STANDING_RULE_SESSIONS
    assert cap == 200
    for i in range(cap + 1):
        p._session_id = "sess-{}".format(i)
        p.on_pre_compress([{"role": "user", "content": "이 색은 쓰지 마"}])
    rules = p._load_standing_rules()
    assert len(rules) == cap
    assert "sess-0" not in rules and "sess-{}".format(cap) in rules


# --- session switches ------------------------------------------------------

def test_reset_with_a_parent_does_not_carry_rules(tmp_path):
    p = _provider(tmp_path)
    p.on_pre_compress([{"role": "user", "content": "vooy 얘기는 하지마"}])
    p.on_session_switch("s2", parent_session_id="s1", reset=True)
    assert "vooy" not in p.on_pre_compress([{"role": "user", "content": "새 일 하자"}])


def test_child_with_its_own_rules_is_not_overwritten_by_parent(tmp_path):
    p = _provider(tmp_path)
    p.on_pre_compress([{"role": "user", "content": "부모 규칙은 쓰지 마"}])
    p.on_session_switch("s1-child", parent_session_id="s1")
    p.on_pre_compress([{"role": "user", "content": "자식 규칙은 넣지 마"}])
    p.on_session_switch("s1-child", parent_session_id="s1")  # same switch replayed
    assert "자식 규칙" in p.on_pre_compress([{"role": "user", "content": "계속"}])


def test_provider_without_a_store_still_returns_the_block(tmp_path):
    p = MemKraftMemoryProvider()  # never initialized: no store, no path
    assert "윗줄에 선" in p.on_pre_compress([{"role": "user", "content": "박스 윗줄에 선 칠하지 마"}])


# --- stale status ------------------------------------------------------------

def test_stale_status_threshold_is_strictly_more_than_a_week():
    today = datetime(2026, 12, 8)
    assert not _stale_status("2026-12-01", "아직 안 불려.", today)  # exactly 7 days
    assert _stale_status("2026-11-30", "아직 안 불려.", today)      # 8 days


def test_unparseable_date_is_not_stale():
    assert not _stale_status("2026-13-40", "- [진행 중] 재시작 뒤 실측 남음", datetime(2026, 12, 8))
