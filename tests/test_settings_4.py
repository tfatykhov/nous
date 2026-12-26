"""Settings to UI, Phase 2 batch 4: the cards "Models, turns and tools" and "Records and server". The shape of their
rows, each parent checked against the code that reads the key, the ranges the readers accept, a read spy over the real
readers (each live key is read after start, and only with its parents on) and a boot test for the restart rows. Every
key is also saved and reset through the real store by the parametrised tests of ``test_settings_store.py``. Only field
names and plain values are asserted. Each test names the mutant it kills."""

from __future__ import annotations

import contextlib
import re
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text

import tests.test_settings_read_spy as spy
from nous.api.models import ApiResponse
from nous.autonomy import registry
from nous.config import Settings
from tests import settings_reads
from tests.settings_reads import scan

RESTART_4 = frozenset({"api_timeout_read", "tool_pruning_enabled", "stable_tool_set_enabled", "tool_notes_enabled"})
# Every row of this batch: (low, high, depends_on), pinned literally so a dropped parent or a moved bound shows
ROWS_4: dict[str, tuple[float | None, float | None, tuple[str, ...]]] = {
    "api_timeout_read": (60, 1800, ()),
    "api_background_streaming_enabled": (None, None, ()),
    "api_background_timeout_read": (30, 3600, ("api_background_streaming_enabled",)),
    "frame_short_reply_max_words": (1, 50, ()),
    "frame_switch_min_hits": (1, 20, ()),
    "session_idle_timeout": (300, 1800, ()),
    "sse_ping_interval": (5, 60, ()),
    "compaction_structured_facts_enabled": (None, None, ("compaction_enabled",)),
    "smart_compress_enabled": (None, None, ()),
    "smart_compress_min_chars": (500, 1000000, ("smart_compress_enabled",)),
    "smart_compress_max_k": (5, 1000, ("smart_compress_enabled",)),
    "smart_compress_elbow_threshold": (0.0, 1.0, ("smart_compress_enabled",)),
    "tool_pruning_enabled": (None, None, ()),
    "keep_last_tool_results": (1, 50, ("tool_pruning_enabled",)),
    "tool_bulk_result_chars": (0, 10000000, ("tool_pruning_enabled",)),
    "stable_tool_set_enabled": (None, None, ()),
    "programmatic_tools_max_concurrent": (3, 32, ("programmatic_tools_enabled",)),
    "web_fetch_max_chars": (1000, 200000, ()),
    "loop_numbers_enabled": (None, None, ()),
    "tool_notes_enabled": (None, None, ("tool_call_log_enabled",)),
}
KEYS_4 = frozenset(ROWS_4)
# On the card outside this batch, with their own tests (the MCP tool cap: tests/test_mcp_client_manager.py)
EARLIER = {"frame_context_enabled", "frame_carry_enabled", "mcp_client_tools_per_server", "mcp_client_schema_max_chars"}
TURNS_GROUPS = ("Model calls", "A turn", "Long conversations", "Tools", "Web pages")
# Kept on the server, with the reasons in the comment above this batch's groups in registry.SETTINGS.
DEFERRED = (
    "model",
    "background_model",
    "browser_task_model",
    "api_backend",
    "api_timeout_connect",
    "thinking_mode",
    "thinking_budget",
    "max_tokens",
    "frame_default_models",
    "keepalive_interval",
    "tool_timeout",
    "tool_soft_trim_chars",
    "tool_soft_trim_head",
    "tool_soft_trim_tail",
    "smart_compress_exempt_tools",
    "compaction_enabled",
    "compaction_hallucination_persist_enabled",
    "compaction_hallucination_guard_enabled",
    "compaction_hallucination_max_suspect_count",
    "compaction_hallucination_fallback_enabled",
    "anti_hallucination_prompt",
    "web_search_daily_limit",
    "browser_task_max_steps",
    "browser_task_timeout_seconds",
    "programmatic_tools_timeout",
    "mcp_client_max_response_bytes",
    "email_tool_enabled",
    "email_max_per_hour",
    "email_content_gate",
    "email_smtp_timeout_seconds",
    "email_max_attachment_mb",
    "email_max_body_file_mb",
    "f026_persistence_enabled",
    "event_bus_enabled",
    "execution_ledger_enabled",
    "execution_ledger_persist_enabled",
    "execution_ledger_retention_days",
    "execution_ledger_detail_enabled",
    "execution_ledger_detail_retention_days",
    "execution_ledger_pending_unknown_after_seconds",
    "undo_journal_enabled",
    "undo_journal_max_entries",
    "undo_journal_max_bytes",
    "context_log_forks_enabled",
    "tool_call_log_enabled",
    "tool_reason_enabled",
    "tool_input_max_chars",
    "tool_reason_max_chars",
    "model_call_log_enabled",
    "model_call_text_enabled",
    "model_call_text_retention_days",
)

by = registry.setting_by_key


@pytest.fixture(scope="module")
def found() -> settings_reads.Scan:
    return scan()


def _funcs(found: settings_reads.Scan, key: str) -> set[tuple[str, str]]:
    return {(r.file, r.func) for r in found.reads if r.field == key}


# ---- shape ---------------------------------------------------------------------------------------------------------


def test_the_two_cards_hold_this_batchs_keys_and_four_wait_for_a_restart():
    # mutant: a key left out, put on another card, marked at once although its component copies it at start, or a
    # deferred key registered
    assert len(KEYS_4) == 20 and len(RESTART_4) == 4
    for key in KEYS_4:
        row = by(key)
        assert row is not None, key
        assert (row.applies == "restart") is (key in RESTART_4), key
        assert row.card == (
            registry.RECORDS if key in {"loop_numbers_enabled", "tool_notes_enabled"} else registry.TURNS
        )
    assert {k: (by(k).low, by(k).high, by(k).depends_on) for k in KEYS_4} == ROWS_4
    turns = [r.group for r in registry.SETTINGS if r.card == registry.TURNS]
    assert tuple(dict.fromkeys(turns)) == TURNS_GROUPS
    assert {r.key for r in registry.SETTINGS if r.card in (registry.TURNS, registry.RECORDS)} == KEYS_4 | EARLIER
    assert {r.group for r in registry.SETTINGS if r.card == registry.RECORDS} == {"What is recorded"}
    for key in DEFERRED:
        assert key in Settings.model_fields and by(key) is None, key


def test_the_help_of_every_row_is_one_short_plain_sentence():
    # mutant: a developer note (feature number, env name, incident date) shown as help
    for key in KEYS_4:
        text_ = Settings.model_fields[key].description or ""
        assert 20 <= len(text_) <= 200, (key, len(text_))
        assert not re.search(r"\bF\d{2,3}\b|\bPR \d|Phase|codex|NOUS_|\bspec\b|\d{4}-\d\d-\d\d", text_), key


# ---- parents and ranges against the code that reads them ----------------------------------------------------------


def test_every_live_key_is_read_where_it_is_used_and_every_restart_key_at_start(found):
    # mutant: a dead control, or a restart row nothing copies at start
    for key in KEYS_4 - RESTART_4:
        assert [r for r in found.reads if r.field == key and not r.start], key
    for key in RESTART_4:
        assert found.start_reads(key), key


def test_the_parents_hold_against_their_readers(found):
    # mutant: each is a parent that was wrong against the reader (see the comment on each)
    # both frame rules read the two knobs, each under its own switch: no one switch turns them off
    for key in ("frame_short_reply_max_words", "frame_switch_min_hits"):
        assert by(key).depends_on == ()
        assert _funcs(found, key) == {
            ("nous/cognitive/frames.py", "FrameEngine._referent_frame"),
            ("nous/cognitive/frames.py", "FrameEngine._carried_frame"),
        }
    # read in _summarize, which only compact() calls, and the runner calls compact() only with compaction_enabled on
    assert by("compaction_structured_facts_enabled").depends_on == ("compaction_enabled",)
    assert _funcs(found, "compaction_structured_facts_enabled") == {
        ("nous/api/compaction.py", "ConversationCompactor._summarize")
    }
    # the pruner returns at once with pruning off
    assert (
        by("keep_last_tool_results").depends_on == by("tool_bulk_result_chars").depends_on == ("tool_pruning_enabled",)
    )
    # the background read timeout is used only by the streamed background call
    assert by("api_background_timeout_read").depends_on == ("api_background_streaming_enabled",)
    assert {f for _, f in _funcs(found, "api_background_timeout_read")} == {
        "HttpxAnthropicClient._aggregate",
        "SdkAnthropicClient.call_streaming_aggregated",
    }
    # run_python exists only with its server switch
    assert by("programmatic_tools_max_concurrent").depends_on == ("programmatic_tools_enabled",)
    # the notes are judged and served only with the tool-call log on
    assert by("tool_notes_enabled").depends_on == ("tool_call_log_enabled",)


def test_the_ranges_never_reach_a_value_the_reader_misreads():
    # mutant: a range that lets 0 recent results through (tool_indices[-0:] keeps every result whole), a fetch cap
    # above the fetch's own ceiling, a pool the dashboard's reserve fills, a conversation idle time past Telegram's
    # own, or a wait short enough to fail a plain reply or let a proxy cut a quiet stream
    from nous.a2ui.sources import _INTERACTIVE_SLOT_RESERVE
    from nous.api.web_tools import _WEB_FETCH_CEILING_CHARS
    from nous.telegram_bot import SESSION_TTL_SECONDS

    # (ROWS_4 pins every bound; these tie the ones a reader decides to the reader's own constant)
    assert by("keep_last_tool_results").low >= 1
    assert by("web_fetch_max_chars").high == _WEB_FETCH_CEILING_CHARS
    assert by("programmatic_tools_max_concurrent").low > _INTERACTIVE_SLOT_RESERVE
    assert by("session_idle_timeout").high == SESSION_TTL_SECONDS


def test_every_row_has_an_env_doc_row_that_points_at_the_screen():
    # mutant: a key on the screen whose env doc row does not say so, or a restart row that does not say it waits
    doc = (Path(__file__).resolve().parents[1] / "docs/reference/environment-variables.md").read_text(encoding="utf-8")
    lines = doc.splitlines()
    for key in KEYS_4:
        alias = Settings.model_fields[key].validation_alias
        env = alias if isinstance(alias, str) else f"NOUS_{key.upper()}"
        (line,) = [x for x in lines if x.startswith(f"| `{env}` |")]
        row = by(key)
        assert f"Also on the dashboard (Settings > {row.card} > {row.group})" in line, key
        assert ("applies after a restart" in line) is (key in RESTART_4), key


# ---- read spy -------------------------------------------------------------------------------------------------------

CHECKED = [by(key) for key in sorted(KEYS_4 - RESTART_4)]


@contextlib.asynccontextmanager
async def _unarmed():
    """Start a component as main does at start: what it reads then is not counted."""
    armed, spy.READS = spy.READS, None
    try:
        yield
    finally:
        spy.READS = armed


def _tool_messages() -> list[dict[str, Any]]:
    """Six bash calls with bulk-sized results, so the pruner reaches its age and size rules."""
    out: list[dict[str, Any]] = [{"role": "user", "content": "clean up the logs"}]
    for i in range(6):
        out.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "bash", "input": {}}]})
        out.append(
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "x" * 60000}]}
        )
    return out


async def _readers(settings: Settings) -> None:
    """The real readers of this batch's live keys, each component built (and started) unarmed, each call made only where
    production makes it (its gate is named beside it)."""
    import httpx

    from nous.api import web_tools
    from nous.api.anthropic_client import HttpxAnthropicClient, SdkAnthropicClient
    from nous.api.models import Conversation, Message
    from nous.api.rest import create_app
    from nous.api.runner import AgentRunner
    from nous.api.smart_compress import smart_compress
    from nous.api.tools import create_programmatic_tools
    from nous.cognitive.frames import FrameEngine
    from nous.cognitive.schemas import CarriedFrame
    from nous.handlers.session_monitor import SessionTimeoutMonitor
    from tests.test_compaction_hallucination_guard import _SUMMARY_WITH_HALLUCINATIONS, _stub_caller

    # the main runner and both API backends; a background call goes through the runner
    runner = spy._build(lambda: AgentRunner(MagicMock(), MagicMock(), MagicMock(), settings))
    for make in (SdkAnthropicClient, HttpxAnthropicClient):
        client = spy._build(lambda make=make: make(settings))
        async with _unarmed():
            await client.start()
        try:
            client.call = AsyncMock(return_value=ApiResponse(content=[], stop_reason="end_turn"))
            if isinstance(client, SdkAnthropicClient):
                client._client.messages.stream = MagicMock(side_effect=ConnectionError("no network in the spy"))
            else:
                client.stream = MagicMock(side_effect=ConnectionError("no network in the spy"))
            runner.set_api_client(client)
            with contextlib.suppress(RuntimeError, ConnectionError):
                await runner._call_api("You are Nous.", [{"role": "user", "content": "hi"}], is_background=True)
        finally:
            async with _unarmed():
                await client.close()
    # the frame rules
    frames = spy._build(lambda: FrameEngine(MagicMock(), settings))
    frames._referent_frame([], "yes please", None, 0, "Shall I run the deploy?")
    frames._carried_frame([], "ok", 0, CarriedFrame(frame_id="task", strength=2, turns=1))
    # the idle check of the session monitor
    monitor = spy._build(lambda: SessionTimeoutMonitor(MagicMock(), settings))
    monitor.touch("sess-spy4", settings.agent_id)
    await monitor._check_timeouts()
    # compaction (the runner calls compact only with compaction_enabled) and the pruner (it checks its own switch)
    compactor = runner._compactor
    if compactor is not None:
        if settings.compaction_enabled:
            conv = Conversation(session_id="sess-spy4")
            for role, content in (
                ("user", "Contact Marcus Webb at marcus.webb@acme.com about Redis port 6380."),
                ("assistant", "Got it."),
                ("user", "Continue."),
            ):
                conv.messages.append(Message(role=role, content=content))
            messages = [{"role": m.role, "content": m.content} for m in conv.messages]
            await compactor.compact(conv, messages, _stub_caller(_SUMMARY_WITH_HALLUCINATIONS), cut_point=2)
        compactor.prune_tool_results(_tool_messages())
    # ingestion-time shortening, on a long repetitive bash output
    listing = "\n".join(f"sync step {i % 25} done, nothing to report" for i in range(4000))
    shortened = await smart_compress("bash", {"command": "sync"}, listing, settings)
    assert not settings.smart_compress_enabled or shortened.text != listing  # the run reached the cut
    # run_python is registered only with programmatic_tools_enabled
    if settings.programmatic_tools_enabled:
        run_python = spy._build(lambda: create_programmatic_tools(AsyncMock(), AsyncMock(), settings))["run_python"]
        await run_python("x = 1")
    # a web fetch, refused before any request (a private address)
    await web_tools._web_fetch("http://127.0.0.1/", _settings=settings)

    # the routes that read per request: the loop numbers, and a chat stream whose runner sends nothing
    async def no_events(*_args: Any, **_kwargs: Any):
        return
        yield

    no_db = MagicMock(session=MagicMock(side_effect=RuntimeError("no database in the spy")))
    app = spy._build(
        lambda: create_app(MagicMock(stream_chat=no_events), MagicMock(), MagicMock(), MagicMock(), no_db, settings)
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nous") as client:
        await client.get("/dashboard/loop-numbers")
        await client.post("/chat/stream", json={"message": "hi"})


async def _run(off: frozenset[str] = frozenset()) -> set[str]:
    """The fields this batch's readers read after start, on a fresh spy with every switch on except ``off``."""
    settings = spy.SpySettings(_env_file=None, agent_id=f"spy-4-{uuid.uuid4().hex[:8]}")
    spy._switches_on(settings, off)
    # server switches a row of ours depends on, on as in prod unless this run turns them off
    for key in ("compaction_enabled", "programmatic_tools_enabled"):
        spy._change(settings, key, key not in off)
    spy.READS = set()
    try:
        await _readers(settings)
        return spy.READS
    finally:
        spy.READS = None


@pytest.mark.postgres_only
async def test_every_live_key_is_read_after_start_and_only_with_its_parents_on(db):
    seen = await _run()
    unread = {s.key for s in CHECKED if s.key not in seen}
    assert not unread, f"never read after start (copied at start, or not reached): {sorted(unread)}"
    # One run per switch, with that switch off and every other on: a child read with its parent off has the wrong
    # parent, and a row that stops being read without naming the switch is missing it. (Turning off all parents of a
    # depth together would let one parent hide a child of another.) The compaction_enabled and
    # programmatic_tools_enabled runs cannot find a wrong child: _readers checks those gates itself, as the runner does.
    switches = {s.key for s in CHECKED if Settings.model_fields[s.key].annotation is bool}
    for parent in sorted({p for s in CHECKED for p in s.depends_on} | switches):
        reached = await _run(frozenset({parent}))
        wrong = {s.key for s in CHECKED if s.key in reached and parent in s.depends_on}
        assert not wrong, f"read although {parent} is off: {sorted(wrong)}"
        hidden = {s.key for s in CHECKED if s.key in seen and s.key not in reached and parent not in s.depends_on}
        assert hidden <= {parent}, f"not read with {parent} off, but not under it: {sorted(hidden)}"


# ---- the restart rows through the real create_components ----------------------------------------------------------


def _seed(agent_id: str, key: str, value: str) -> tuple[tuple[str, dict], ...]:
    """A saved row with its matching record, as the store writes them (``value`` is JSON)."""
    args = {"a": agent_id, "k": key, "v": value}
    return (
        (
            "INSERT INTO nous_system.autonomy_settings (agent_id, key, value, updated_by) "
            "VALUES (:a, :k, CAST(:v AS jsonb), 'owner')",
            args,
        ),
        (
            "INSERT INTO nous_system.autonomy_settings_log (agent_id, key, old_value, new_value, actor) "
            "VALUES (:a, :k, NULL, CAST(:v AS jsonb), 'owner')",
            args,
        ),
    )


@pytest.mark.postgres_only
def test_the_restart_rows_reach_the_dispatcher_and_the_api_client_at_start_and_a_later_save_waits(monkeypatch):
    """Through the real create_components: the saved stable-tool-set switch reaches the tool dispatcher and the saved
    read timeout the API client, both copied once at start; a save after start changes neither."""
    import nous.main as main
    from nous.autonomy import tool_guard
    from tests.test_autonomy_boot import _run as run_scenario
    from tests.test_autonomy_boot import _settings, _sql

    agent_id = f"test-settings-4-boot-{uuid.uuid4().hex[:8]}"
    settings = _settings(agent_id)

    async def already_migrated(engine: Any) -> None:
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO nous_system.agents (id, name, config) VALUES (:id, 'x', '{}')"), {"id": agent_id}
            )

    monkeypatch.setattr(main, "run_migrations", already_migrated)

    async def scenario() -> None:
        await _sql(
            settings, *_seed(agent_id, "stable_tool_set_enabled", "false"), *_seed(agent_id, "api_timeout_read", "77")
        )
        components: dict | None = None
        try:
            components = await main.create_components(settings)
            store, dispatcher = components["autonomy"], components["dispatcher"]
            client = components["api_client"].claude
            # mutant: the first load skips the rows (the components start with the server's values)
            assert dispatcher._stable_tool_set_enabled is False and settings.stable_tool_set_enabled is False
            assert settings.api_timeout_read == 77 and client._client.timeout == 77.0
            # mutant: a save after start sets a restart key in place
            assert await store.set_setting("stable_tool_set_enabled", True, "owner") is True
            assert await store.set_setting("api_timeout_read", 300, "owner") is True
            assert settings.stable_tool_set_enabled is False and dispatcher._stable_tool_set_enabled is False
            assert settings.api_timeout_read == 77 and client._client.timeout == 77.0
            assert store.restart_saved == {"stable_tool_set_enabled": True, "api_timeout_read": 300}
        finally:
            if components is not None:
                await main.shutdown_components(components)
            await _sql(
                settings,
                ("DELETE FROM nous_system.autonomy_settings WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.autonomy_settings_log WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM heart.rubric_versions WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.agents WHERE id = :a", {"a": agent_id}),
            )
            tool_guard.install(None)

    run_scenario(scenario)
