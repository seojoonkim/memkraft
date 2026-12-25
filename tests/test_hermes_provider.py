import hashlib
from datetime import datetime, timedelta
import multiprocessing
from unittest import mock

import pytest

pytest.importorskip("agent.memory_provider")

from memkraft.hermes_provider import MemKraftMemoryProvider


@pytest.fixture(autouse=True)
def _isolate_memkraft_dir(monkeypatch):
    monkeypatch.delenv("MEMKRAFT_DIR", raising=False)


def _sync_turn_in_process(home, token, start):
    provider = MemKraftMemoryProvider()
    provider.initialize("shared", hermes_home=home)
    start.wait(timeout=10)
    provider.sync_turn(
        "Concurrent token {} {}".format(token, "x" * 220),
        "Recorded.",
        session_id="shared",
    )


def test_completed_turn_is_persisted_and_recalled_on_next_turn(tmp_path):
    hermes_home = tmp_path / "hermes-home"
    provider = MemKraftMemoryProvider()
    provider.initialize(
        "session-a",
        hermes_home=str(hermes_home),
        platform="cli",
        agent_context="primary",
        agent_identity="test",
    )

    provider.sync_turn(
        "My compatibility codename is QuartzFalcon.",
        "I will remember that.",
        session_id="session-a",
        messages=[
            {"role": "user", "content": "My compatibility codename is QuartzFalcon."},
            {"role": "assistant", "content": "I will remember that."},
        ],
    )

    recall = provider.prefetch("QuartzFalcon", session_id="session-a")

    assert "QuartzFalcon" in recall
    assert any(path.is_file() for path in (hermes_home / "memkraft").rglob("*.md"))


def test_sync_turn_accepts_generic_provenance_and_platform_message_ids(tmp_path):
    provider = MemKraftMemoryProvider()
    provider.initialize("fallback-session", hermes_home=str(tmp_path))

    provider.sync_turn(
        "Artifact title: Generic Provenance Contract",
        "Completed artifact body.",
        session_id="artifact-session",
        metadata={
            "parent_session_id": "parent-session", "lineage_key": "lineage-1",
            "platform": "telegram", "chat_id": 42, "thread_id": 7,
            "account_id": "acct", "profile": "default", "agent_identity": "general-agent",
            "timestamp": "2026-08-17T12:00:00Z", "origin_kind": "original",
        },
        messages=[
            {"role": "user", "content": "Artifact title", "message_id": 100},
            {"role": "assistant", "content": "Completed", "id": "101"},
        ],
    )

    result = provider._store.search_artifacts(
        "Generic Provenance Contract",
        provenance={"session_id": "artifact-session", "profile": "default"},
    )[0]
    assert result["provenance"] == {
        "session_id": "artifact-session", "parent_session_id": "parent-session",
        "lineage_key": "lineage-1", "platform": "telegram", "chat_id": "42",
        "thread_id": "7", "account_id": "acct", "profile": "default",
        "agent_identity": "general-agent", "user_platform_message_id": "100",
        "assistant_platform_message_id": "101", "timestamp": "2026-08-17T12:00:00Z",
        "origin_kind": "original",
    }


def test_sync_turn_extracts_user_and_assistant_as_role_specific_evidence(tmp_path):
    provider = MemKraftMemoryProvider()
    provider.initialize("role-separated", hermes_home=str(tmp_path))

    with mock.patch.object(provider._store, "extract") as extract:
        provider.sync_turn(
            "The user evidence is QuartzFalcon.",
            "The assistant evidence is EmberOtter.",
            session_id="role-separated",
            messages=[
                {"role": "user", "content": "The user evidence is QuartzFalcon."},
                {"role": "assistant", "content": "The assistant evidence is EmberOtter."},
            ],
        )

    assert extract.call_args_list == [
        mock.call(
            "The user evidence is QuartzFalcon.",
            source="hermes:role-separated#user",
        ),
        mock.call(
            "The assistant evidence is EmberOtter.",
            source="hermes:role-separated#assistant",
        ),
    ]


def test_sync_turn_preserves_legacy_combined_extraction_without_role_messages(tmp_path):
    provider = MemKraftMemoryProvider()
    provider.initialize("legacy-combined", hermes_home=str(tmp_path))

    with mock.patch.object(provider._store, "extract") as extract:
        provider.sync_turn("User evidence.", "Assistant evidence.",
                           session_id="legacy-combined")

    extract.assert_called_once_with(
        "User: User evidence.\nAssistant: Assistant evidence.",
        source="hermes:legacy-combined",
    )


def test_sync_turn_preserves_completed_turn_chunk_bytes(tmp_path):
    provider = MemKraftMemoryProvider()
    provider.initialize("persisted-bytes", hermes_home=str(tmp_path))

    with mock.patch.object(provider._store, "extract"):
        provider.sync_turn("User evidence.", "Assistant evidence.", session_id="persisted-bytes")

    digest = hashlib.sha256(b"persisted-bytes").hexdigest()[:16]
    note = tmp_path / "memkraft" / "live-notes" / (
        "hermes-session-{}-000001.md".format(digest)
    )
    stamp = "Recorded: **{}**".format(datetime.now().strftime("%Y-%m-%d"))
    assert note.read_bytes() == (
        "# Hermes session {0} chunk 1\n\n"
        "## Completed turn\n\n"
        "{1}\nUser: User evidence.\nAssistant: Assistant evidence.\n\n"
    ).format(digest, stamp).encode("utf-8")


@pytest.mark.parametrize(
    ("user_content", "assistant_content", "expected_calls"),
    [
        (
            "",
            "Assistant only.",
            [mock.call("User: \nAssistant: Assistant only.", source="hermes:empty-side")],
        ),
        (
            "User only.",
            "",
            [mock.call("User: User only.\nAssistant: ", source="hermes:empty-side")],
        ),
        ("", "", []),
    ],
)
def test_sync_turn_skips_extraction_for_empty_side(
    tmp_path, user_content, assistant_content, expected_calls
):
    provider = MemKraftMemoryProvider()
    provider.initialize("empty-side", hermes_home=str(tmp_path))

    with mock.patch.object(provider._store, "extract") as extract:
        provider.sync_turn(user_content, assistant_content, session_id="empty-side")

    assert extract.call_args_list == expected_calls


def test_sync_turn_uses_switched_session_when_caller_omits_session_id(tmp_path):
    hermes_home = tmp_path / "hermes-home"
    provider = MemKraftMemoryProvider()
    provider.initialize("session-a", hermes_home=str(hermes_home))
    provider.on_session_switch("session-b", parent_session_id="session-a")

    provider.sync_turn(
        "The second compatibility codename is EmberOtter.",
        "Recorded.",
    )

    recall = provider.prefetch("EmberOtter", session_id="session-b")
    assert "EmberOtter" in recall


def test_completed_turn_is_retained_even_when_structured_extraction_succeeds(tmp_path):
    provider = MemKraftMemoryProvider()
    provider.initialize("mixed", hermes_home=str(tmp_path))

    provider.sync_turn(
        "My mixed-turn codename is CopperBadger and the budget is $10.",
        "Recorded.",
        session_id="mixed",
    )

    assert "CopperBadger" in provider.prefetch("CopperBadger", session_id="mixed")


def test_lossy_slug_equivalent_session_ids_remain_isolated(tmp_path):
    provider = MemKraftMemoryProvider()
    provider.initialize("a:b", hermes_home=str(tmp_path))
    provider.sync_turn("The colon session token is IndigoMoth.", "Recorded.", session_id="a:b")
    provider.on_session_switch("ab", parent_session_id="a:b")
    provider.sync_turn("The plain session token is ScarletPuma.", "Recorded.", session_id="ab")

    notes = sorted((tmp_path / "memkraft" / "live-notes").glob("hermes-session-*.md"))
    assert len(notes) == 2
    contents = [path.read_text(encoding="utf-8") for path in notes]
    assert sum("IndigoMoth" in content for content in contents) == 1
    assert sum("ScarletPuma" in content for content in contents) == 1


def test_session_turn_files_rotate_before_exceeding_configured_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMKRAFT_HERMES_TURN_FILE_BYTES", "512")
    provider = MemKraftMemoryProvider()
    provider.initialize("large", hermes_home=str(tmp_path))

    for index in range(6):
        provider.sync_turn(
            "Rotation token {} {}".format(index, "x" * 180),
            "Recorded.",
            session_id="large",
        )

    notes = sorted((tmp_path / "memkraft" / "live-notes").glob("hermes-session-*.md"))
    assert len(notes) >= 2
    assert all(path.stat().st_size <= 512 for path in notes)


def test_large_multibyte_turn_stays_bounded_after_chunk_index_grows(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMKRAFT_HERMES_TURN_FILE_BYTES", "512")
    provider = MemKraftMemoryProvider()
    provider.initialize("many-chunks", hermes_home=str(tmp_path))

    provider.sync_turn(
        "ASCII payload {}".format("x" * 6000),
        "Recorded.",
        session_id="many-chunks",
    )

    notes = sorted((tmp_path / "memkraft" / "live-notes").glob("hermes-session-*.md"))
    assert len(notes) >= 10
    assert all(path.stat().st_size <= 512 for path in notes)
    joined = b"".join(path.read_bytes().split(b"\n\n", 1)[1] for path in notes)
    assert joined.decode("utf-8").count("x") == 6000


def test_multibyte_character_rolls_to_next_chunk_when_one_byte_remains(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMKRAFT_HERMES_TURN_FILE_BYTES", "512")
    provider = MemKraftMemoryProvider()
    provider.initialize("utf8-boundary", hermes_home=str(tmp_path))

    digest = hashlib.sha256(b"utf8-boundary").hexdigest()[:16]
    directory = tmp_path / "memkraft" / "live-notes"
    directory.mkdir(parents=True, exist_ok=True)
    first = directory / "hermes-session-{}-000001.md".format(digest)
    header = "# Hermes session {} chunk 1\n\n".format(digest).encode("utf-8")
    first.write_bytes(header + b"x" * (511 - len(header)))

    provider.sync_turn("Boundary token 가나.", "Recorded.", session_id="utf8-boundary")

    notes = sorted(directory.glob("hermes-session-*.md"))
    contents = [path.read_text(encoding="utf-8") for path in notes]
    assert len(notes) >= 2
    assert all(path.stat().st_size <= 512 for path in notes)
    assert any("Boundary token 가나." in content for content in contents)


def test_concurrent_processes_preserve_all_turns_within_byte_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMKRAFT_HERMES_TURN_FILE_BYTES", "512")
    home = str(tmp_path)
    tokens = ["ProcessToken{:02d}".format(index) for index in range(12)]
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    processes = [
        ctx.Process(target=_sync_turn_in_process, args=(home, token, start))
        for token in tokens
    ]

    for process in processes:
        process.start()
    start.set()
    for process in processes:
        process.join(timeout=20)
        assert process.exitcode == 0

    notes = sorted((tmp_path / "memkraft" / "live-notes").glob("hermes-session-*.md"))
    assert notes
    assert all(path.stat().st_size <= 512 for path in notes)
    content = "\n".join(path.read_text(encoding="utf-8") for path in notes)
    assert all(content.count(token) == 1 for token in tokens)


def test_completed_turn_remains_recallable_after_provider_reinitialization(tmp_path):
    first = MemKraftMemoryProvider()
    first.initialize("durable", hermes_home=str(tmp_path))
    first.sync_turn("The durable token is CobaltHeron.", "Recorded.", session_id="durable")

    second = MemKraftMemoryProvider()
    second.initialize("durable", hermes_home=str(tmp_path))

    assert "CobaltHeron" in second.prefetch("CobaltHeron", session_id="durable")


@pytest.mark.parametrize("mode", ["", "warn"])
def test_install_check_default_and_warn_expose_report_without_failing(tmp_path, monkeypatch, mode):
    if mode:
        monkeypatch.setenv("MEMKRAFT_INSTALL_CHECK", mode)
    report = {"consistent": False, "reasons": ["editable_redirect"]}
    with mock.patch("memkraft.hermes_provider.installation_report", return_value=report):
        provider = MemKraftMemoryProvider()
        provider.initialize("warn", hermes_home=str(tmp_path))
    assert provider._installation_report == report


def test_install_check_strict_rejects_inconsistent_install(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMKRAFT_INSTALL_CHECK", "strict")
    report = {"consistent": False, "reasons": ["version_mismatch"]}
    with mock.patch("memkraft.hermes_provider.installation_report", return_value=report):
        with pytest.raises(RuntimeError, match="version_mismatch"):
            MemKraftMemoryProvider().initialize("strict", hermes_home=str(tmp_path))


def test_install_check_off_skips_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMKRAFT_INSTALL_CHECK", "off")
    with mock.patch("memkraft.hermes_provider.installation_report") as probe:
        provider = MemKraftMemoryProvider()
        provider.initialize("off", hermes_home=str(tmp_path))
    probe.assert_not_called()
    assert provider._installation_report is None


def test_installation_report_method_returns_fresh_report():
    report = {"consistent": True, "reasons": []}
    with mock.patch("memkraft.hermes_provider.installation_report", return_value=report):
        assert MemKraftMemoryProvider().installation_report() == report


def test_install_check_warn_catches_probe_exception_and_initializes(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMKRAFT_INSTALL_CHECK", "warn")
    with mock.patch("memkraft.hermes_provider.installation_report", side_effect=OSError("metadata unavailable")):
        provider = MemKraftMemoryProvider()
        provider.initialize("warn-exception", hermes_home=str(tmp_path))
    assert provider._store is not None
    assert provider._installation_report["reasons"] == ["probe_exception"]
    assert provider._installation_report["errors"] == ["OSError: metadata unavailable"]


def test_install_check_strict_wraps_probe_exception(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMKRAFT_INSTALL_CHECK", "strict")
    with mock.patch("memkraft.hermes_provider.installation_report", side_effect=OSError("metadata unavailable")):
        with pytest.raises(RuntimeError, match="probe_exception"):
            MemKraftMemoryProvider().initialize("strict-exception", hermes_home=str(tmp_path))


def test_hermes_manager_loads_entrypoint_despite_warn_duplicate_report(tmp_path, monkeypatch):
    from importlib.metadata import EntryPoint
    from agent.memory_manager import MemoryManager

    monkeypatch.setenv("MEMKRAFT_INSTALL_CHECK", "warn")
    manager = MemoryManager()

    class Context:
        def register_memory_provider(self, provider):
            manager.add_provider(provider)

    report = {"consistent": False, "reasons": ["duplicate_distributions"]}
    register = EntryPoint("memkraft", "memkraft.hermes_provider:register", "hermes_agent.memory_providers").load()
    with mock.patch("memkraft.hermes_provider.installation_report", return_value=report):
        register(Context())
        provider = manager.get_provider("memkraft")
        assert provider is not None
        provider.initialize("manager", hermes_home=str(tmp_path))
    assert provider._installation_report == report


def test_recalled_turn_shows_the_date_it_was_recorded(tmp_path):
    """Recall lines must say when a turn was stored, so stale facts are visible."""
    provider = MemKraftMemoryProvider()
    provider.initialize("dated", hermes_home=str(tmp_path))
    old_day = datetime.now() - timedelta(days=45)
    with mock.patch("memkraft.hermes_provider.datetime") as clock:
        clock.now.return_value = old_day
        provider.sync_turn("Deploy target for OrchidLynx is staging-eu.", "Noted.",
                           session_id="dated")

    recall = provider.prefetch("OrchidLynx deploy target", session_id="dated")

    assert "OrchidLynx" in recall
    assert "(recorded {})".format(old_day.strftime("%Y-%m-%d")) in recall


def test_recall_lists_the_newer_value_of_a_changed_fact_first(tmp_path):
    """A fact that changed must show its current value above the old one."""
    provider = MemKraftMemoryProvider()
    provider.initialize("changed", hermes_home=str(tmp_path))
    old_day = datetime.now() - timedelta(days=40)
    with mock.patch("memkraft.hermes_provider.datetime") as clock:
        clock.now.return_value = old_day
        # The older note matches the query words better, so it ranks first.
        provider.sync_turn("PelicanQuartz deploy region is eu-west and PelicanQuartz deploy runs nightly.",
                           "Noted.", session_id="changed-old")
    provider.sync_turn("PelicanQuartz moved to ap-south.", "Noted.", session_id="changed-new")

    recall = provider.prefetch("PelicanQuartz deploy region", session_id="changed-new")

    assert "ap-south" in recall and "eu-west" in recall
    assert recall.index("ap-south") < recall.index("eu-west")


def test_fresh_turn_gets_the_search_recency_bonus(tmp_path):
    """The stored stamp uses the date form the scorer reads for recency."""
    provider = MemKraftMemoryProvider()
    provider.initialize("fresh", hermes_home=str(tmp_path))
    provider.sync_turn("Cache warmup owner is TidalHeron.", "Noted.", session_id="fresh")

    from memkraft._regexes import _DATE_BRACKET_RE
    stored = [p.read_text(encoding="utf-8") for p in (tmp_path / "memkraft").rglob("*.md")
              if "TidalHeron" in p.read_text(encoding="utf-8")]
    assert stored and all(_DATE_BRACKET_RE.search(text) for text in stored)


@pytest.mark.parametrize("filler", [206, 221, 232])
def test_chunk_split_never_cuts_a_word_in_half(tmp_path, monkeypatch, filler):
    monkeypatch.setenv("MEMKRAFT_HERMES_TURN_FILE_BYTES", "512")
    provider = MemKraftMemoryProvider()
    provider.initialize("split", hermes_home=str(tmp_path))
    tokens = ["SplitToken{:02d}".format(index) for index in range(12)]
    for token in tokens:
        provider.sync_turn("Token {} {}".format(token, "y" * filler), "Recorded.", session_id="split")

    notes = sorted((tmp_path / "memkraft" / "live-notes").glob("hermes-session-*.md"))
    assert all(path.stat().st_size <= 512 for path in notes)
    for token in tokens:
        assert sum(path.read_text(encoding="utf-8").count(token) for path in notes) == 1, token


def test_recall_dates_legacy_artifacts_from_their_session_id(tmp_path):
    """Turns stored before the stamp still show a date, taken from the session id."""
    provider = MemKraftMemoryProvider()
    provider.initialize("cron_abc_20260917_083000", hermes_home=str(tmp_path))
    with mock.patch("memkraft.hermes_provider._recorded_stamp", return_value=""):
        provider.sync_turn("Legacy fact: BasaltWren runs nightly.", "Noted.",
                           session_id="cron_abc_20260917_083000")
    for note in (tmp_path / "memkraft" / "live-notes").glob("*.md"):
        note.unlink()

    recall = provider.prefetch("BasaltWren nightly", session_id="other")

    assert "BasaltWren" in recall
    assert "(recorded 2026-09-17)" in recall


def test_recall_skips_another_cron_jobs_prompt_but_keeps_its_outcome(tmp_path):
    """A stored cron prompt quoted mid-text must not come back as a memory.

    The snippet comes from deep inside the job prompt, so it carries none of the
    scheduler markers itself; it still is another job's instructions.
    """
    provider = MemKraftMemoryProvider()
    provider.initialize("cron_jobx_20261101_083000", hermes_home=str(tmp_path))
    prompt = (
        "[IMPORTANT: You are running as a scheduled cron job. DELIVERY: your final response "
        "is delivered automatically.]\n\n" + ("Background filler sentence for the job. " * 12)
        + "\nSTEP 7: rotate the QuartzFinch ledger and post the QuartzFinch digest to the team."
    )
    provider.sync_turn(prompt, "Rotated the QuartzFinch ledger; digest had 4 entries.",
                       session_id="cron_jobx_20261101_083000")
    provider.sync_turn("QuartzFinch ledger owner is Simon.", "Noted.", session_id="chat-1")

    recall = provider.prefetch("QuartzFinch ledger digest", session_id="chat-2")

    assert "QuartzFinch ledger owner is Simon" in recall
    assert "digest had 4 entries" in recall
    assert "STEP 7" not in recall


def test_cron_job_prompt_is_stored_as_stub_but_outcome_is_kept(tmp_path):
    """A scheduled run's prompt is not stored in full; its outcome stays recallable.

    Recall already refuses to surface stored cron prompts, so keeping them only
    grows the store (and the entity extractor input) with text nobody reads.
    """
    provider = MemKraftMemoryProvider()
    session = "cron_joby_20261108_083000"
    provider.initialize(session, hermes_home=str(tmp_path))
    prompt = (
        "[IMPORTANT: You are running as a scheduled cron job. DELIVERY: your final response "
        "is delivered automatically.]\n\n## Your previous run's output\n```\n# Cron Job: Daily ledger\n"
        + ("Old run text about PelicanMoss. " * 60)
        + "\n```\nSTEP 3: rotate the PelicanMoss ledger."
    )
    provider.sync_turn(prompt, "Rotated the PelicanMoss ledger; 7 entries archived.",
                       session_id=session)

    base = provider._store.base_dir
    stored = "\n".join(p.read_text(encoding="utf-8") for p in (base / "artifacts").glob("*.md"))
    stored += "\n".join(p.read_text(encoding="utf-8") for p in (base / "live-notes").glob("*.md"))
    assert "STEP 3: rotate" not in stored
    assert "Old run text about PelicanMoss" not in stored
    assert "scheduled job prompt omitted: Daily ledger" in stored
    assert "7 entries archived" in stored

    recall = provider.prefetch("PelicanMoss ledger archived", session_id="chat-9")
    assert "7 entries archived" in recall


def test_silent_cron_run_is_not_stored(tmp_path):
    """A scheduled run that answered only [SILENT] leaves nothing in the store."""
    provider = MemKraftMemoryProvider()
    session = "cron_quiet_20261201_083000"
    provider.initialize(session, hermes_home=str(tmp_path))
    prompt = ("[IMPORTANT: You are running as a scheduled cron job. DELIVERY: your final "
              "response is delivered automatically.]\n\nCheck the HeronSlate queue.")
    provider.sync_turn(prompt, "[SILENT]", session_id=session)
    base = provider._store.base_dir
    stored = list((base / "artifacts").glob("*.md")) + list((base / "live-notes").glob("*.md"))
    assert stored == []

    # A cron run with a real outcome, and an ordinary chat that says [SILENT], are kept.
    provider.sync_turn(prompt, "HeronSlate queue had 3 stuck items; cleared them.", session_id=session)
    provider.sync_turn("Reply [SILENT] if HeronSlate is fine", "[SILENT]", session_id="chat-2")
    stored = "\n".join(p.read_text(encoding="utf-8") for p in (base / "artifacts").glob("*.md"))
    assert "3 stuck items" in stored
    assert "Reply [SILENT] if HeronSlate is fine" in stored


def test_ordinary_turn_mentioning_cron_is_stored_in_full(tmp_path):
    provider = MemKraftMemoryProvider()
    provider.initialize("chat-1", hermes_home=str(tmp_path))
    text = "Why did the job say 'You are running as a scheduled cron job' in my chat? " + "x" * 900
    provider.sync_turn("Please fix the daily cron for KestrelDune. " + text, "Will do.", session_id="chat-1")
    base = provider._store.base_dir
    stored = "\n".join(p.read_text(encoding="utf-8") for p in (base / "artifacts").glob("*.md"))
    assert "Please fix the daily cron for KestrelDune" in stored


def test_aggregate_question_recalls_every_part_of_the_answer(tmp_path):
    """Count/total questions need all sessions holding a part, not just five."""
    provider = MemKraftMemoryProvider()
    provider.initialize("agg", hermes_home=str(tmp_path))
    inbox = tmp_path / "memkraft" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    for i in range(8):
        (inbox / "trip-{}.md".format(i)).write_text(
            "# Camping trip {i}\\n\\nI went on a camping trip to park {i} for {d} days.\\n".format(i=i, d=i + 1),
            encoding="utf-8",
        )
    recall = provider.prefetch("How many days did I spend on camping trips in total?", session_id="agg")
    assert sum(1 for n in range(8) if "trip-{}.md".format(n) in recall) == 8


def test_ordinary_question_keeps_five_note_budget(tmp_path):
    from memkraft.hermes_provider import _recall_width

    assert _recall_width("What did I say about the camping trip?") == 5
    assert _recall_width("캠핑 몇 번 갔었지?") == 10
    assert _recall_width("") == 5


def test_recall_skips_notes_already_sent_earlier_in_the_session(tmp_path):
    """A note sent on an earlier turn is still in context; send a fresh one instead."""
    provider = MemKraftMemoryProvider()
    provider.initialize("chat", hermes_home=str(tmp_path))
    for n in range(8):
        provider.sync_turn("QuillHeron rollout note {} is region-{}.".format(n, n), "Noted.",
                           session_id="note-{}".format(n))

    first = provider.prefetch("QuillHeron rollout note", session_id="chat")
    second = provider.prefetch("QuillHeron rollout note", session_id="chat")

    first_lines = {l for l in first.splitlines() if l.startswith("- ")}
    second_lines = {l for l in second.splitlines() if l.startswith("- ")}
    assert first_lines and second_lines
    assert not first_lines & second_lines


def test_recall_repeats_a_note_after_compression_or_in_another_chat(tmp_path):
    provider = MemKraftMemoryProvider()
    provider.initialize("chat", hermes_home=str(tmp_path))
    provider.sync_turn("Deploy target for OrchidWren is staging-ap.", "Noted.", session_id="old")

    first = provider.prefetch("OrchidWren deploy target", session_id="chat")
    other_chat = provider.prefetch("OrchidWren deploy target", session_id="other")
    provider.on_session_switch("chat-2", parent_session_id="chat", reason="compression")
    after_compress = provider.prefetch("OrchidWren deploy target", session_id="chat-2")

    assert "staging-ap" in first
    assert "staging-ap" in other_chat
    assert "staging-ap" in after_compress
