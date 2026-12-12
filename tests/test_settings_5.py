"""Settings to UI, Phase 2 batch 5: the "Background work and goals" card and the added rows of "Heartbeat, alerts and
companion". The shape of the rows, each parent checked against the code that reads the key, the plain help, the env doc
pointers, a read spy that runs the real readers of every live key after start (and not with a parent off), and a boot
test for the restart rows. Every key is also saved and reset through the real store by the parametrised tests of
``test_settings_store.py``. Only field names and plain values are asserted. Each test names the mutant it kills."""

from __future__ import annotations

import datetime
import json
import re
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

import tests.test_settings_read_spy as spy
from nous.autonomy import registry
from nous.config import Settings
from tests import settings_reads
from tests.settings_reads import scan

RESTART_5 = frozenset(
    {
        "subtask_hardening_enabled",
        "subtask_payload_schema_enabled",
        "subtask_outcome_persistence_enabled",
        "goals_tick_seconds",
        "event_loop_watchdog_timeout_seconds",
    }
)
LIVE_5 = frozenset(
    {
        "subtask_max_attempts",
        "subtask_report_min_summary_chars",
        "subtask_force_tool_on_penultimate",
        "subtask_poll_interval",
        "subtask_cleanup_timeout_seconds",
        "inline_subtask_timeout",
        "result_inbox_max_age_hours",
        "result_inbox_max_items",
        "result_inbox_body_max_chars",
        "status_line_enabled",
        "promise_watcher_interval_seconds",
        "promise_watcher_max_items",
        "schedule_check_interval",
        "dag_tick_interval",
        "dag_delivery_bus_enabled",
        "dag_delivery_agent_summary_enabled",
        "dag_delivery_agent_summary_timeout_seconds",
        "dag_delivery_max_attempts",
        "dag_delivery_batch_size",
        "dag_check_reconciliation_batch_size",
        "dag_node_timeout_grace_seconds",
        "dag_fix_llm_timeout_seconds",
        "goal_activity_enabled",
        "f099_quiet_hours_active_grace_minutes",
        "heartbeat_dynamic_sync_ticks",
        "fault_detector_sleep_max_gap_hours",
        "fault_detector_consecutive_error_threshold",
        "fault_detector_zero_change_threshold",
        "fault_detector_ratio_collapse_threshold",
        "fault_detector_ratio_baseline_window",
        "fault_detector_canary_top_k",
        "fault_detector_process_log_retention_days",
        "a2ui_compose_timeout_seconds",
        "a2ui_app_stale_after_s",
        "a2ui_max_live_apps",
        "a2ui_agent_action_timeout_seconds",
        "a2ui_push_timeout_seconds",
        "a2ui_outbox_replay_window",
        "a2ui_surface_retention_days",
        "a2ui_outbox_nonlive_retention_hours",
    }
)
KEYS_5 = RESTART_5 | LIVE_5
BACKGROUND_GROUPS = ("Background tasks", "Chains and follow-ups", "Schedules", "Workflows", "Goals and teams")
HEARTBEAT_GROUPS = ("Heartbeat", "Fault alerts", "Companion app")
# The heartbeat rows of 1b, left to their own tests.
HEARTBEAT_1B = frozenset(
    {
        "heartbeat_tick_interval",
        "heartbeat_quiet_start",
        "heartbeat_quiet_end",
        "heartbeat_daily_token_budget",
        "heartbeat_health_interval",
        "heartbeat_self_initiated_interval",
    }
)
# Left as server settings (the reasons are in the registry's comments above the groups): a family of the security
# table, read before the store load or by a validator, written by a validator, a model name, or not a plain type.
DEFERRED = (
    "subtask_workers",
    "intentions_enabled",
    "continuation_enabled",
    "result_inbox_enabled",
    "goals_enabled",
    "goals_max_active_sessions",
    "goals_reserved_slots",
    "goals_queue_headroom",
    "goals_pacing_enabled",
    "goals_timezone",
    "goal_tool_grants_enabled",
    "intention_cards_enabled",
    "continuation_max_concurrent",
    "continuation_max_attempts",
    "continuation_debounce_seconds",
    "continuation_max_wait_seconds",
    "continuation_lease_seconds",
    "continuation_turn_timeout_seconds",
    "schedule_continuation_enabled",
    "schedule_max_continuation_turns",
    "schedule_catch_up_cap",
    "schedule_policies_enabled",
    "schedule_active_run_max_age_seconds",
    "schedule_guards_enabled",
    "schedule_guard_commands",
    "work_queue_max_dags_per_tick",
    "result_inbox_dag_scheduled",
    "dag_result_delivery_enabled",
    "dag_delivery_telegram_enabled",
    "dag_approval_nodes_enabled",
    "dag_approval_default_wait_seconds",
    "dag_approval_max_wait_seconds",
    "dag_approval_proceed_default_enabled",
    "dag_max_parked_dags",
    "dag_callback_execution_enabled",
    "dag_workspace_safety_enabled",
    "dag_fix_llm_dispatch_enabled",
    "dag_fix_llm_model",
    "dag_node_reaper_enabled",
    "dag_token_budget_enforcement_enabled",
    "dag_frame_concurrency_enabled",
    "dag_global_max_concurrent_by_frame",
    "dag_stall_detection_enabled",
    "dag_node_default_stall_timeout",
    "dag_node_max_stall_timeout",
    "dag_node_default_timeout",
    "dag_node_max_timeout",
    "dag_tick_timeout",
    "promise_watcher_since",
    "heartbeat_enabled",
    "heartbeat_model",
    "heartbeat_tuning_enabled",
    "heartbeat_tuning_interval_hours",
    "event_loop_watchdog_enabled",
    "memory_write_health_enabled",
    "a2ui_enabled",
    "a2ui_compose_model",
    "a2ui_compose_max_per_hour",
    "a2ui_action_rate_per_minute",
    "a2ui_agent_actions_enabled",
    "a2ui_push_enabled",
    "a2ui_telegram_notify_enabled",
)

by = registry.setting_by_key


@pytest.fixture(scope="module")
def found() -> settings_reads.Scan:
    return scan()


def _funcs(found: settings_reads.Scan, key: str) -> set[tuple[str, str]]:
    return {(r.file, r.func) for r in found.reads if r.field == key}


# ---- shape ---------------------------------------------------------------------------------------------------------


def test_the_cards_hold_this_batchs_keys_in_their_groups_and_five_wait_for_a_restart():
    # mutant: a key left out, put in another card, marked to apply at once although its reader copies it at start, or
    # a deferred key (a security family, a limit, a pre-load read) registered anyway
    assert len(KEYS_5) == 45 and len(RESTART_5) == 5
    for key in KEYS_5:
        row = by(key)
        assert row is not None, key
        assert (row.applies == "restart") is (key in RESTART_5), key
    background = [r for r in registry.SETTINGS if r.card == registry.BACKGROUND]
    heartbeat = [r for r in registry.SETTINGS if r.card == registry.HEARTBEAT]
    assert {r.key for r in background} | {r.key for r in heartbeat} - HEARTBEAT_1B == KEYS_5
    assert tuple(dict.fromkeys(r.group for r in background)) == BACKGROUND_GROUPS
    assert tuple(dict.fromkeys(r.group for r in heartbeat)) == HEARTBEAT_GROUPS
    # the card comes before the heartbeat card on the screen (the order of SETTINGS is the screen's)
    cards = list(dict.fromkeys(r.card for r in registry.SETTINGS))
    assert cards.index(registry.BACKGROUND) + 1 == cards.index(registry.HEARTBEAT)
    for key in DEFERRED:
        assert by(key) is None, key
    limits = {limit.key for limit in registry.LIMITS}
    assert not limits & {r.key for r in registry.SETTINGS}


def test_the_help_of_every_row_is_one_short_plain_sentence():
    # mutant: a developer note (feature number, spec, env name, a symbol) shown as help
    for key in KEYS_5:
        help_text = Settings.model_fields[key].description or ""
        assert 20 <= len(help_text) <= 200, (key, len(help_text))
        assert not re.search(r"\bF\d{2,3}\b|\bPR \d|Phase|codex|NOUS_|\bspec\b|\d{4}-\d\d-\d\d|→|[<>*_`]", help_text), (
            key
        )


def test_every_row_has_an_env_doc_row_that_points_at_the_screen():
    # mutant: a key on the screen whose env doc row does not say so, or a restart row that does not say it waits
    doc = (Path(__file__).resolve().parents[1] / "docs/reference/environment-variables.md").read_text(encoding="utf-8")
    lines = doc.splitlines()
    for key in KEYS_5:
        alias = Settings.model_fields[key].validation_alias
        env = alias if isinstance(alias, str) else f"NOUS_{key.upper()}"
        (line,) = [x for x in lines if x.startswith(f"| `{env}` |")]
        row = by(key)
        assert f"Also on the dashboard (Settings > {row.card} > {row.group})" in line, key
        assert ("applies after a restart" in line) is (key in RESTART_5), key


# ---- parents and ranges against the code that reads them ----------------------------------------------------------


def test_every_live_key_is_read_where_it_is_used_and_every_restart_key_at_start(found):
    # mutant: a dead control (no reader at use), or a restart row nothing reads at start
    for key in LIVE_5:
        assert [r for r in found.reads if r.field == key and not r.start], key
    for key in RESTART_5:
        assert [r for r in found.reads if r.field == key and r.start], key


def test_the_parents_hold_against_their_readers(found):
    # mutant: each is a parent that was wrong against the reader (see the comment on each)
    # the token sweep of finished workflows reads the batch size whether or not results are delivered
    assert by("dag_delivery_batch_size").depends_on == ("heartbeat_enabled", "dag_enabled")
    assert ("nous/dag/orchestrator.py", "DAGOrchestrator._sweep_unclaimed_tokens") in _funcs(
        found, "dag_delivery_batch_size"
    )
    # the workflow loop runs inside the heartbeat runner, which main builds only with the heartbeat on
    assert by("dag_tick_interval").depends_on == ("heartbeat_enabled",)
    # the result text cap is also read by a team's log, with or without the inbox
    assert by("result_inbox_body_max_chars").depends_on == ()
    assert any(file == "nous/goals/team_log.py" for file, _ in _funcs(found, "result_inbox_body_max_chars"))
    # the quiet-hours grace is read for goal, judge and job messages too, not only for chains
    assert by("f099_quiet_hours_active_grace_minutes").depends_on == ()
    # the hardened executor's knobs are read only on the hardened path
    for key in ("subtask_max_attempts", "subtask_report_min_summary_chars", "subtask_force_tool_on_penultimate"):
        assert by(key).depends_on == ("subtask_hardening_enabled",), key
        assert _funcs(found, key) == {("nous/handlers/subtask_executor.py", "execute_hardened")}, key
    # the process log is pruned by the sleep handler, not by a heartbeat check
    assert by("fault_detector_process_log_retention_days").depends_on == ("fault_detector_enabled",)
    # a server-only parent is allowed: no parent is a deferred row of another card
    for row in registry.SETTINGS:
        if row.key in KEYS_5:
            for parent in row.depends_on:
                own = by(parent)
                assert own is None or own.card == row.card, (row.key, parent)


def test_the_ranges_stay_inside_what_the_readers_take():
    # mutant: a range that lets a loop spin (0 s between checks) or a value past the field's own bounds
    for key in (
        "subtask_poll_interval",
        "schedule_check_interval",
        "dag_tick_interval",
        "promise_watcher_interval_seconds",
        "goals_tick_seconds",
    ):
        assert by(key).low > 0, key
    # a promise ping of more than 15 rows goes past Telegram's message limit
    assert by("promise_watcher_max_items").high == 15
    # the watchdog's own floor: a shorter stall kills a healthy process on a slow tick
    assert by("event_loop_watchdog_timeout_seconds").low >= 30


# ---- read spy ------------------------------------------------------------------------------------------------------

# Keys the run below cannot reach, each with why and the test of the code that reads it.
UNREACHED: dict[str, str] = {
    "goal_activity_enabled": "read by the goal routes, built only with goals on (test_goal_routes_activity)",
    "fault_detector_process_log_retention_days": "read at the end of a whole sleep run, after every phase "
    "(test_fault_detector)",
    "dag_fix_llm_timeout_seconds": "read when a failed step's fix is chosen inside a workflow round "
    "(test_f066_1_llm_dispatch)",
}
# Read with its parent off, but only for what was started while the parent was on: a refine, refresh or close of an
# app whose action was stamped before agent actions were turned off still waits out that action's time.
READ_BUT_NOT_USED = {"a2ui_agent_action_timeout_seconds": "a2ui_agent_actions_enabled"}


def _subtask(**kw: Any) -> MagicMock:
    from nous.storage.models import Subtask

    row = MagicMock(spec=Subtask)
    row.id = uuid.uuid4()
    row.task = "spy task"
    row.parent_session_id = None
    row.timeout_seconds = 60
    row.frame_type = None
    row.model = None
    row.notify = False
    row.metadata_ = {}
    row.dag_node_id = None
    for k, v in kw.items():
        setattr(row, k, v)
    return row


async def _once(make_loop, holder) -> None:
    """Run a ``while self._running`` loop for one pass: its first sleep stops it."""

    async def stop_after(_seconds: float) -> None:
        holder._running = False

    with patch("asyncio.sleep", stop_after):
        holder._running = True
        await make_loop()


async def _workflows(db, settings: Settings, agent: str) -> None:
    """One workflow round's sweeps and the delivery of a finished workflow, through a real store, as the heartbeat's
    workflow loop runs them (main builds the orchestrator under dag_enabled)."""
    from nous.dag.delivery import DAGResultDelivery
    from nous.dag.orchestrator import DAGOrchestrator
    from nous.dag.schemas import DAGCreateRequest, DAGNodeSpec, DAGNodeType
    from nous.dag.store import DAGStore

    store = DAGStore(db, agent, settings)
    dag = await store.create(
        DAGCreateRequest(
            name="spy", nodes=[DAGNodeSpec(name="notify", type=DAGNodeType.callback, instructions="Report")]
        )
    )
    await store.update_dag_status(dag.id, "completed", result_summary="All good")
    runner = SimpleNamespace(run_turn=AsyncMock(return_value=("A summary.", MagicMock(), {})))
    delivery = spy._build(lambda: DAGResultDelivery(settings, agent_id=agent, bus=AsyncMock(), runner=runner))
    orchestrator = spy._build(
        lambda: DAGOrchestrator(
            store, subtask_mgr=AsyncMock(), dynamic_loader=AsyncMock(), settings=settings, delivery=delivery
        )
    )
    await orchestrator._sweep_leaked_heartbeat_checks()
    await orchestrator._sweep_unclaimed_tokens()
    # a round whose token count is not complete yet defers the delivery while tries are left
    with patch.object(orchestrator, "_reconcile_token_accounting", AsyncMock(return_value=False)):
        await orchestrator._deliver_terminal_dags()
    await orchestrator._deliver_terminal_dags()


async def _background(db, settings: Settings, off: frozenset[str], agent: str) -> None:
    from nous.a2ui import actions as a2ui_actions
    from nous.a2ui.compose import SurfaceComposer
    from nous.a2ui.push import PushService
    from nous.a2ui.service import SurfaceService
    from nous.a2ui.sources import _source_budget_seconds
    from nous.api.runner import AgentRunner
    from nous.api.tools import create_subtask_tools
    from nous.brain import continuation
    from nous.cognitive.layer import CognitiveLayer
    from nous.handlers.subtask_worker import SubtaskWorkerPool
    from nous.handlers.task_scheduler import _runs_due
    from nous.heartbeat.commitment_watcher import CommitmentWatcher
    from nous.heartbeat.fault_detector import ProcessFaultCheck, RetrievalCanaryCheck
    from nous.heartbeat.runner import HeartbeatRunner

    def on(*keys: str) -> bool:
        return not off & set(keys)

    # tasks (main builds the pool and registers the task tools under subtask_enabled)
    if on("subtask_enabled"):
        heart = MagicMock()
        heart.subtasks = AsyncMock()
        heart.subtasks.dequeue = AsyncMock(return_value=None)
        heart.subtasks.create = AsyncMock(return_value=_subtask())
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=("done", MagicMock(), {}))
        pool = spy._build(lambda: SubtaskWorkerPool(runner=runner, heart=heart, settings=settings))
        await pool._execute_subtask(_subtask())
        await _once(lambda: pool._worker_loop("w0"), pool)
        tools = spy._build(lambda: create_subtask_tools(heart, settings, runner=None))
        await tools["spawn_task"](task="spy inline", await_result=True, _session_id="spy")
    # results of tasks (pre_turn reads the inbox only with it on)
    continuation.clip_body("x" * 5000, settings)
    if on("result_inbox_enabled"):
        layer = spy._build(lambda: object.__new__(CognitiveLayer))
        layer._settings = settings
        layer._heart = SimpleNamespace(
            result_inbox=SimpleNamespace(claim=AsyncMock(return_value=([], 0)), touch_channel=AsyncMock())
        )
        await layer._inject_result_inbox("sess-spy", "telegram:1", "prompt", {})
    # the status line of a background call
    agent_runner = spy._build(lambda: object.__new__(AgentRunner))
    agent_runner._settings = settings
    agent_runner._status_note(SimpleNamespace(kind="subtask"), 1, 10, 0, 20, None, thinking_off=True)
    # schedules (main builds the scheduler under schedule_enabled)
    if on("schedule_enabled"):
        now = datetime.datetime.now(datetime.UTC)
        due = SimpleNamespace(
            catch_up_policy="enqueue_missed_with_cap",
            catch_up_cap=3,
            next_fire_at=now - datetime.timedelta(hours=1),
            cron_expr=None,
            interval_seconds=600,
            max_fires=None,
            fire_count=0,
        )
        _runs_due(due, now, settings)
    # a message to the owner in quiet hours, while the owner chats
    async with db.session() as session:
        await continuation.owner_push_after(session, agent, settings, channel="telegram:1")
    # the heartbeat and what runs inside its runner (main builds it under heartbeat_enabled)
    if on("heartbeat_enabled"):
        hb = spy._build(
            lambda: HeartbeatRunner(
                settings=settings,
                registry=MagicMock(),
                runner=MagicMock(),
                brain=MagicMock(),
                heart=MagicMock(),
                bus=None,
                http_client=None,
                dynamic_loader=SimpleNamespace(sync=AsyncMock()),
            )
        )
        hb._tick = AsyncMock()
        await _once(hb._loop, hb)
        with patch("asyncio.sleep", AsyncMock()):
            await hb._sleep_one_dag_interval()
        if on("dag_enabled"):
            await _workflows(db, settings, agent)
        if on("promise_watcher_enabled"):
            watcher = spy._build(lambda: CommitmentWatcher(MagicMock(), settings, AsyncMock()))
            assert watcher.interval_seconds
            await watcher._pick([])
        if on("fault_detector_enabled"):
            await spy._build(lambda: ProcessFaultCheck(db=db, settings=settings, agent_id=agent)).run()
            with tempfile.TemporaryDirectory() as root:
                canary = Path(root) / "canary.jsonl"
                canary.write_text(json.dumps({"query": "deploy", "gold_ids": ["x"]}) + "\n")
                spy._change(settings, "fault_detector_canary_path", str(canary))
                heart = SimpleNamespace(search_facts=AsyncMock(return_value=[]))
                await spy._build(lambda: RetrievalCanaryCheck(heart=heart, settings=settings)).run()
    # the companion (main builds it under a2ui_enabled)
    if on("a2ui_enabled"):
        service = spy._build(lambda: SurfaceService(db, settings))
        await service.replay(0)
        await service.expire_sweep()
        await service._reconcile_cap()
        _source_budget_seconds(settings, for_compose=True)
        # an app's action stamped earlier, checked when the app is refined (taps refuse with the switch off)
        stamp = {"at": datetime.datetime.now(datetime.UTC).isoformat()}
        a2ui_actions._stamp_is_fresh(stamp, settings)
        # a push to the app; the service's own check (``configured``) reads the switch
        push = spy._build(lambda: PushService(db, settings))
        push._client_config = MagicMock()
        spy._change(settings, "a2ui_fcm_service_account_file", "/spy/service-account.json")
        with (
            patch.object(PushService, "_recipients", AsyncMock(return_value=[("i", "t")])),
            patch.object(PushService, "_access_token", AsyncMock(return_value="token")),
            patch.object(PushService, "_send_one", AsyncMock()),
        ):
            await push._send({"k": "v"}, ttl_seconds=60, high_priority=False)
        if on("a2ui_compose_enabled"):
            composer = spy._build(lambda: SurfaceComposer(MagicMock(), settings, MagicMock()))
            composer._fallback("spy", "now", [], {}, "agent", 1)


CHECKED = [s for s in registry.SETTINGS if s.key in LIVE_5]


async def _workload(db, off: frozenset[str] = frozenset()) -> set[str]:
    agent = "spy-settings-5"
    await spy._sweep(db, agent)
    settings = spy.SpySettings(_env_file=None, agent_id=agent)
    spy._switches_on(settings, off)
    spy.READS = set()
    try:
        await _background(db, settings, off, agent)
        seen = spy.READS
    finally:
        spy.READS = None
        await spy._sweep(db, agent)
    return seen


@pytest.mark.postgres_only
async def test_every_live_key_is_read_after_start_and_only_with_its_parents_on(db):
    seen = await _workload(db)
    unread = {s.key for s in CHECKED if s.key not in seen}
    assert unread == set(UNREACHED), (
        f"read after start but still listed: {sorted(set(UNREACHED) - unread)}; never read after start: "
        f"{sorted(unread - set(UNREACHED))}"
    )
    # One parent off at a time, the rest on: a wrong parent listed beside right ones (all of them off together would
    # hide the reader) is still caught.
    still_read: dict[str, str] = {}
    for parent in sorted({p for s in CHECKED for p in s.depends_on}):
        reached = await _workload(db, frozenset({parent}))
        wrong = {s.key for s in CHECKED if s.key in seen and s.key in reached and parent in s.depends_on}
        still_read |= {key: parent for key in wrong if READ_BUT_NOT_USED.get(key) == parent}
        assert not wrong - set(still_read), f"read although {parent} is off: {sorted(wrong - set(still_read))}"
    assert still_read == READ_BUT_NOT_USED


# ---- restart rows through the real start -------------------------------------------------------------------------


@pytest.mark.postgres_only
def test_saved_task_switches_reach_the_task_tools_at_start_and_a_later_save_waits(monkeypatch):
    """The two task switches saved before a start are applied by the first load, before the task tools are
    registered: spawn_sync is offered. A save after start changes neither the setting nor the tools."""
    import nous.main as main
    from nous.autonomy import tool_guard
    from tests.test_autonomy_boot import _run, _settings, _sql

    agent_id = f"test-settings-5-{uuid.uuid4().hex[:8]}"
    settings = _settings(agent_id)
    object.__setattr__(settings, "subtask_enabled", True)

    async def already_migrated(engine: Any) -> None:
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO nous_system.agents (id, name, config) VALUES (:id, 'x', '{}')"), {"id": agent_id}
            )

    monkeypatch.setattr(main, "run_migrations", already_migrated)

    def seed(key: str) -> tuple[tuple[str, dict], ...]:
        return (
            (
                "INSERT INTO nous_system.autonomy_settings (agent_id, key, value, updated_by) "
                "VALUES (:a, :k, CAST('true' AS jsonb), 'owner')",
                {"a": agent_id, "k": key},
            ),
            (
                "INSERT INTO nous_system.autonomy_settings_log (agent_id, key, old_value, new_value, actor) "
                "VALUES (:a, :k, NULL, CAST('true' AS jsonb), 'owner')",
                {"a": agent_id, "k": key},
            ),
        )

    async def scenario() -> None:
        await _sql(settings, *seed("subtask_hardening_enabled"), *seed("subtask_payload_schema_enabled"))
        components: dict | None = None
        try:
            components = await main.create_components(settings)
            # mutant: the first load skips restart rows, so the tools are registered with the server's values
            assert settings.subtask_hardening_enabled is True and settings.subtask_payload_schema_enabled is True
            assert components["dispatcher"].is_registered("spawn_sync")
            # mutant: a save after start sets the key in place
            assert await components["autonomy"].set_setting("subtask_payload_schema_enabled", False, "owner") is True
            assert settings.subtask_payload_schema_enabled is True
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

    _run(scenario)


def test_the_watchdog_takes_its_stall_time_when_it_starts():
    # mutant: the restart row's start read moved before the store load (main.build_app arms it after create_components)
    import inspect

    import nous.main as main

    source = inspect.getsource(main.build_app)
    assert source.index("create_components(settings)") < source.index("start_event_loop_watchdog(settings)")
