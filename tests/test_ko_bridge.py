import pytest

from memkraft.ko_bridge import bridge


def _provider(tmp_path, monkeypatch):
    pytest.importorskip("agent.memory_provider")
    from memkraft.hermes_provider import MemKraftMemoryProvider

    monkeypatch.delenv("MEMKRAFT_DIR", raising=False)
    monkeypatch.setenv("MEMKRAFT_INSTALL_CHECK", "off")
    home = tmp_path / "hermes-home"
    provider = MemKraftMemoryProvider()
    provider.initialize("s", hermes_home=str(home), platform="cli", agent_context="primary")
    return provider, home / "memkraft"


def test_korean_question_recalls_english_written_note(tmp_path, monkeypatch):
    provider, base = _provider(tmp_path, monkeypatch)
    (base / "ops-notes.md").write_text(
        "# Ops notes\n\n- Sano approvals mode is auto because manual approvals stalled the gateway.\n",
        encoding="utf-8",
    )
    (base / "lunch.md").write_text("# Lunch\n\n- Noodles on Friday.\n", encoding="utf-8")

    hits = provider._recall_hits("사노 승인 모드 왜 자동이야?", want=5)

    assert any(str(h.get("file", "")).endswith("ops-notes.md") for h in hits)


def test_bridge_leaves_non_korean_queries_unchanged():
    assert bridge("Mac mini Tailscale IP") == "Mac mini Tailscale IP"
    assert bridge("") == ""


def test_bridge_appends_terms_once_and_keeps_the_question():
    out = bridge("게이트웨이 재시작 게이트웨이")
    assert out.startswith("게이트웨이 재시작 게이트웨이 ")
    assert out.split().count("gateway") == 1
    assert "restart" in out.split()
    # A term already present in English is not appended again.
    assert bridge("gateway 게이트웨이").split().count("gateway") == 1
