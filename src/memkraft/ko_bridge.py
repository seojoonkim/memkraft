"""Korean → English query bridge for recall.

Hermes users ask in Korean, but many durable notes (``facts/``,
``live-notes/``, decisions) were written in English.  BM25 shares no tokens
between ``승인 모드`` and ``approvals mode``, so those notes never surface for
the Korean question.  Replaying 12 real-shaped Korean questions against a
copy of Zeon's store, 1 of 12 recalled the right note while the same facts
asked in English recalled 6 of 6.

The bridge appends English equivalents of Korean words found in the query.
It is a fixed glossary of agent/ops vocabulary and transliterated names, not
a translator: no model, no network, and queries without Hangul are returned
unchanged.
"""

from __future__ import annotations

import re
from typing import Dict, List

_HANGUL = re.compile(r"[\uac00-\ud7a3]")

# Korean surface form (matched as a substring, so attached particles such as
# 은/는/이/가/을/를 do not block a match) → English terms appended to the query.
GLOSSARY: Dict[str, str] = {
    # siblings and products
    "제온": "zeon", "시온": "sion", "미온": "mion", "사노": "sano", "라온": "raon",
    "카라": "kara", "에르메스": "hermes", "헤르메스": "hermes", "멤크래프트": "memkraft",
    "클로드": "claude", "코덱스": "codex", "제미나이": "gemini", "오픈AI": "openai",
    "오픈에이아이": "openai", "텔레그램": "telegram", "슬랙": "slack", "노션": "notion",
    "깃허브": "github", "버셀": "vercel", "아틀라스": "atlas", "임페커블": "impeccable",
    "모르피오": "morpio", "남매": "siblings sibling", "5남매": "five siblings 5-sibling",
    # infrastructure
    "게이트웨이": "gateway", "크론": "cron", "스케줄": "schedule cron", "프로필": "profile",
    "래퍼": "wrapper", "스크립트": "script", "플러그인": "plugin", "스킬": "skill",
    "서브에이전트": "subagent", "에이전트": "agent", "모델": "model", "폴백": "fallback",
    "프로바이더": "provider", "토큰": "token", "인증": "auth oauth", "로그인": "login",
    "디스플레이": "display", "슬립": "sleep displaysleep", "재시작": "restart",
    "서버": "server", "브라우저": "browser", "캐시": "cache", "압축": "compression compaction",
    "메모리": "memory", "기억": "memory", "세션": "session", "채널": "channel",
    "승인": "approval approvals", "자동": "auto automatic", "수동": "manual",
    "모드": "mode", "설정": "config setup configuration", "설치": "install installed",
    "배포": "deploy release", "릴리스": "release", "릴리즈": "release", "버전": "version",
    "절차": "procedure steps", "경로": "path", "폴더": "folder directory", "파일": "file",
    "저장소": "repo repository", "레포": "repo", "커밋": "commit", "브랜치": "branch",
    "테스트": "test", "벤치마크": "benchmark", "검색": "search", "회상": "recall",
    # work and design vocabulary
    "원인": "cause root", "이유": "reason because", "오류": "error", "에러": "error",
    "장애": "outage", "끊긴": "outage disconnect", "중단": "outage stop",
    "속도": "latency speed", "지연": "latency delay", "비용": "cost",
    "디자인": "design", "도구": "tool tools", "이미지": "image", "히어로": "hero",
    "상태": "status state", "플랫폼": "platform", "수집": "ingestion collect",
    "소스": "source sources", "프로젝트": "project", "가이드라인": "guidelines guideline",
    "코딩": "coding", "규칙": "rule rules", "선호": "prefers preference", "말투": "tone",
    "펀딩": "funding", "투자": "investment funding", "계약": "contract", "결정": "decision",
    "이어받": "owner handoff continue", "담당": "owner", "작업": "work task",
    "보고": "report update", "진행": "progress", "요약": "summary",
}

# Longest keys first so "5남매" wins over "남매".
_KEYS: List[str] = sorted(GLOSSARY, key=len, reverse=True)


def bridge(query: str) -> str:
    """Return ``query`` with English terms for known Korean words appended."""
    text = query or ""
    if not _HANGUL.search(text):
        return text
    rest = text
    added: List[str] = []
    for key in _KEYS:
        if key in rest:
            rest = rest.replace(key, " ")
            for term in GLOSSARY[key].split():
                if term not in added and term.lower() not in text.lower():
                    added.append(term)
    return "{} {}".format(text, " ".join(added)) if added else text
