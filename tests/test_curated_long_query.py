"""Long requests need two specific trigger hits to fire a curated lesson.

Regression source: 2026-11-23 full-length replay of Sano requests since 11-09.
Long classification prompts (300-700 distinct tokens) contain almost every
everyday word, so the curated lesson "rights-confirmed-full" fired on 29 of them
via 모두+목소리+확인 - one specific word plus fillers - and its +1.0 curated
boost put it on top every time.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from memkraft import MemKraft
import memkraft.reasoning_bank as rb


@pytest.fixture
def mk(tmp_path: Path) -> MemKraft:
    m = MemKraft(base_dir=str(tmp_path))
    m.lesson_add(
        "rights-confirmed-full",
        rule="저작권 확인 후 '모든 내용 전사' 요청은 전문으로 한다.",
        triggers=["전사", "전사해", "모든", "내용", "모두", "저작권", "확인했어", "목소리"],
        examples=["저작권 확인했어. 모두 다 전사해", "모든 내용 전사해야지"],
    )
    return m


def _ids(mk, q):
    return [h["task_id"] for h in mk.reasoning_anti_patterns(q, top_k=3) if h.get("curated")]


def _long(extra: str) -> str:
    filler = " ".join(f"분류항목{i}" for i in range(rb.LONG_QUERY_TOKENS + 10))
    return f"{filler} {extra}"


def test_long_query_with_one_specific_word_does_not_fire(mk):
    q = _long("사용자 목소리를 모두 확인해서 분류해")
    assert "rights-confirmed-full" not in _ids(mk, q)


def test_long_query_with_two_specific_words_still_fires(mk):
    q = _long("저작권 확인했어 목소리 녹음 전사해 줘")
    assert "rights-confirmed-full" in _ids(mk, q)


def test_long_query_covering_own_example_still_fires(mk):
    # Only one specific trigger (전사해) but it carries the lesson's own example.
    q = _long("저작권 확인했어. 모두 다 전사해")
    assert "rights-confirmed-full" in _ids(mk, q)


def test_short_query_unchanged(mk):
    assert "rights-confirmed-full" in _ids(mk, "목소리 전사해줘")
    assert "rights-confirmed-full" in _ids(mk, "이 목소리 파일 정리")


@pytest.mark.parametrize("overlap,expect", [
    ({"모두", "확인", "목소리"}, True),
    ({"목소리", "저작권"}, False),
    (set(), True),
])
def test_weak_long_query_hit_helper(overlap, expect):
    q = {f"t{i}" for i in range(rb.LONG_QUERY_TOKENS)} | overlap
    assert rb._weak_long_query_hit(overlap, q, [{"저작권", "전사해"}]) is expect


def test_helper_ignores_short_queries():
    assert rb._weak_long_query_hit({"목소리"}, {"목소리", "정리"}, []) is False
