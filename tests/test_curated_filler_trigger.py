"""Curated lessons must not fire when every shared word is a filler word.

Regression source: 2026-11-23 replay of 2,304 real Sano requests since 11-09.
One curated lesson ("rights-confirmed-full"), whose trigger list was built from a
one-off request ("저작권 확인했어. 모두 다 전사해"), matched 14 unrelated requests
83 times on 모두/모든/내용/확인 alone.  None of them was about transcription.
Two-word overlaps (모두+확인) slipped past the single-generic-word guard.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from memkraft import MemKraft


@pytest.fixture
def mk(tmp_path: Path) -> MemKraft:
    m = MemKraft(base_dir=str(tmp_path))
    m.lesson_add(
        "rights-confirmed-full",
        rule="저작권 확인 후 '모든 내용 전사' 요청은 전문으로 한다.",
        triggers=["전사", "전사해", "모든", "내용", "모두", "저작권", "확인했어"],
        examples=["저작권 확인했어. 모두 다 전사해", "모든 내용 전사해야지"],
    )
    m.lesson_add(
        "deploy-check", rule="배포 후 실제 URL을 확인한다.",
        triggers=["배포", "확인"], examples=["배포하고 확인해줘"],
    )
    return m


def _ids(mk, q):
    return [h["task_id"] for h in mk.reasoning_anti_patterns(q, top_k=3) if h.get("curated")]


@pytest.mark.parametrize("query", [
    "쓰레드에서 지난 두달간의 글과 댓글을 모두 수집해보고 정리해",
    "앞으로 이메일 보낼때는 직전에 나한테 최종적으로 확인 받고 보내자",
    "모두 확인해봐",
    "모든 내용 다시 정리해줘",
])
def test_filler_only_overlap_does_not_fire(mk, query):
    assert "rights-confirmed-full" not in _ids(mk, query)


@pytest.mark.parametrize("query", [
    "이 영상 전사해줘",
    "저작권 확인했어 다 올려",
    "모든 내용 전사해야지",
])
def test_specific_trigger_still_fires(mk, query):
    assert "rights-confirmed-full" in _ids(mk, query)


def test_filler_plus_specific_still_fires(mk):
    assert "deploy-check" in _ids(mk, "배포 확인해줘")


def test_stored_examples_still_recall(mk):
    assert mk.lesson_check()["ok"] is True
