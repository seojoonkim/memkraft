"""Recall must not spend two top-5 slots on a reply and the message it quotes."""
import pytest

pytest.importorskip("agent.memory_provider")

from memkraft.hermes_provider import _diversify_hits


def _hit(file, snippet):
    return {"file": file, "snippet": snippet, "score": 1.0}


ANSWER = ("결정 대기열에 형 판단이 필요한 게 2건 남았어. 둘 다 사노가 올린 거야. | 사노 | "
          "1. 캡처에 개인 Gmail용 OAuth 비밀키가 노출됐어. 새 키로 바꾸고 새 연결이 잘 되는지 확인한 다음")


def test_reply_quoting_an_answer_folds_into_the_answer():
    hits = [
        _hit("artifacts/a.md", "Assistant: " + ANSWER),
        _hit("artifacts/b.md", 'User: [Replying to: "' + ANSWER),
        _hit("artifacts/c.md", "Playa 로그인 서명 키가 진단 기록에 섞여 나왔어. 의존하는 곳을 확인한 뒤 키를 바꿀지 정해야 해."),
    ]
    assert [h["file"] for h in _diversify_hits(hits)] == ["artifacts/a.md", "artifacts/c.md"]


def test_same_wording_with_different_numbers_stays_separate():
    a = "제온 압축 기준을 바꿨어. 지금 기준은 120000 토큰이고 지난주 압축 횟수는 102회였어."
    b = "제온 압축 기준을 바꿨어. 지금 기준은 160000 토큰이고 지난주 압축 횟수는 102회였어."
    hits = [_hit("artifacts/a.md", a), _hit("artifacts/b.md", b)]
    assert len(_diversify_hits(hits)) == 2


def test_short_snippets_are_never_folded_by_overlap():
    hits = [_hit("f1.md", "User: 엉 해줘"), _hit("f2.md", "User: 엉 해줘 지금")]
    assert len(_diversify_hits(hits)) == 2


def test_related_but_different_facts_stay():
    hits = [
        _hit("f1.md", "메인 모델은 아스트라 6.3이고 첫 번째 폴백은 페이블 5.2로 정했어. 다섯 남매 모두 같아."),
        _hit("f2.md", "카라 프로필은 메인 아스트라 6.3, 첫 폴백 오퍼스 5.6이야. 기본 프로필은 그대로 뒀어."),
    ]
    assert len(_diversify_hits(hits)) == 2
