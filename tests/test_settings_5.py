"""Settings to UI, Phase 2 batch 5: the "Background work and goals" card and the added rows of "Heartbeat, alerts and
companion". The shape of the rows, each parent checked against the code that reads the key, the plain help, the env doc
pointers, a read spy that runs the real readers of every live key after start (and not with a parent off), and a test
of the restart row. Every key is also saved and reset through the real store by the parametrised tests of
``test_settings_store.py``. Only field names and plain values are asserted. Each test names the mutant it kills."""

from __future__ import annotations

import datetime
import re
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete

import tests.test_settings_read_spy as spy
from nous.autonomy import registry
from nous.config import Settings
from tests import settings_reads
from tests.settings_reads import scan

RESTART_5 = frozenset({"goals_tick_seconds"})
LIVE_5 = frozenset(
    {
        "subtask_poll_interval",
        "subtask_cleanup_timeout_seconds",
        "inline_subtask_timeout",
        "result_inbox_max_age_hours",
        "result_inbox_max_items",
        "result_inbox_body_max_chars",
        "status_line_enabled",
        "schedule_check_interval",
        "dag_tick_interval",
        "dag_delivery_bus_enabled",
        "dag_check_reconciliation_batch_size",
        "dag_fix_llm_timeout_seconds",
        "goal_activity_enabled",
        "heartbeat_dynamic_sync_ticks",
        "a2ui_compose_timeout_seconds",
        "a2ui_app_stale_after_s",
        "a2ui_page_cards_enabled",
        "a2ui_page_cards_ask_first",
        "a2ui_max_live_pages",
        "a2ui_page_max_bytes",
        "a2ui_page_publish_timeout_seconds",
        "a2ui_max_live_apps",
        "a2ui_push_timeout_seconds",
        "a2ui_outbox_replay_window",
        "a2ui_surface_retention_days",
        "a2ui_outbox_nonlive_retention_hours",
        "companion_chat_enabled",
        "companion_updates_telegram",
        "companion_proof_required",
    }
)
KEYS_5 = RESTART_5 | LIVE_5
BACKGROUND_GROUPS = ("Background tasks", "Schedules", "Workflows", "Goals and teams")
HEARTBEAT_GROUPS = ("Heartbeat", "Companion app")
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
    # left after review: the agent checks itself less, attempt counts, sends, watchdogs, fault alert tunings, a record
    # of autonomous work, and the window that refuses a second tap
    "subtask_hardening_enabled",
    "subtask_report_min_summary_chars",
    "subtask_force_tool_on_penultimate",
    "subtask_payload_schema_enabled",
    "subtask_max_attempts",
    "subtask_outcome_persistence_enabled",
    "dag_delivery_agent_summary_enabled",
    "dag_delivery_agent_summary_timeout_seconds",
    "dag_delivery_max_attempts",
    "dag_delivery_batch_size",
    "dag_node_timeout_grace_seconds",
    "f099_quiet_hours_active_grace_minutes",
    "event_loop_watchdog_timeout_seconds",
    "fault_detector_sleep_max_gap_hours",
    "fault_detector_consecutive_error_threshold",
    "fault_detector_zero_change_threshold",
    "fault_detector_ratio_collapse_threshold",
    "fault_detector_ratio_baseline_window",
    "fault_detector_canary_top_k",
    "fault_detector_process_log_retention_days",
    "a2ui_agent_action_timeout_seconds",
)

by = registry.setting_by_key


@pytest.fixture(scope="module")
def found() -> settings_reads.Scan:
    return scan()


def _funcs(found: settings_reads.Scan, key: str) -> set[tuple[str, str]]:
    return {(r.file, r.func) for r in found.reads if r.field == key}


# ---- shape ---------------------------------------------------------------------------------------------------------


def test_the_cards_hold_this_batchs_keys_in_their_groups_and_one_waits_for_a_restart():
    # mutant: a key left out, put in another card, marked to apply at once although its reader copies it at start, or
    # a deferred key (a security family, a limit, a pre-load read) registered anyway
    assert len(KEYS_5) == 30 and len(RESTART_5) == 1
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
    # the workflow loop runs inside the heartbeat runner, which main builds only with the heartbeat on
    assert by("dag_tick_interval").depends_on == ("heartbeat_enabled",)
    # the result text cap is also read by a team's log, with or without the inbox
    assert by("result_inbox_body_max_chars").depends_on == ()
    assert any(file == "nous/goals/team_log.py" for file, _ in _funcs(found, "result_inbox_body_max_chars"))
    # micro apps exist only through the composer, which main builds only with composing on
    for key in ("a2ui_compose_timeout_seconds", "a2ui_max_live_apps", "a2ui_app_stale_after_s"):
        assert by(key).depends_on == ("a2ui_enabled", "a2ui_compose_enabled"), key
    # a server-only parent is allowed: no parent is a deferred row of another card
    for row in registry.SETTINGS:
        if row.key in KEYS_5:
            for parent in row.depends_on:
                own = by(parent)
                assert own is None or own.card == row.card, (row.key, parent)


# Every row's (low, high) and parents, written out so a changed bound or a dropped parent fails here. Each parent was
# checked against its reader: the switch main builds the reader's component under, or the switch the reader tests.
ROWS_5: dict[str, tuple[float | None, float | None, tuple[str, ...]]] = {
    # an idle worker's wait: under half a second the pool spins on the queue
    "subtask_poll_interval": (0.5, 60.0, ("subtask_enabled",)),
    "subtask_cleanup_timeout_seconds": (5, 600, ("subtask_enabled",)),
    "inline_subtask_timeout": (10, 3600, ("subtask_enabled",)),
    "result_inbox_max_age_hours": (1, 720, ("result_inbox_enabled",)),
    # task results are marked delivered when they are put into a turn: at most 20 x 8000 characters of them at once
    "result_inbox_max_items": (1, 20, ("result_inbox_enabled",)),
    # also read by a team's log and the reconcilers, with or without the inbox
    "result_inbox_body_max_chars": (200, 8000, ()),
    "status_line_enabled": (None, None, ()),
    "schedule_check_interval": (10, 3600, ("schedule_enabled",)),
    # the workflow loop runs inside the heartbeat runner; it sleeps this long whether or not workflows are on
    "dag_tick_interval": (5, 3600, ("heartbeat_enabled",)),
    "dag_delivery_bus_enabled": (None, None, ("heartbeat_enabled", "dag_enabled", "dag_result_delivery_enabled")),
    "dag_check_reconciliation_batch_size": (1, 200, ("heartbeat_enabled", "dag_enabled")),
    "dag_fix_llm_timeout_seconds": (1.0, 60.0, ("heartbeat_enabled", "dag_enabled", "dag_fix_llm_dispatch_enabled")),
    "goal_activity_enabled": (None, None, ("goals_enabled",)),
    "goals_tick_seconds": (5, 3600, ("goals_enabled",)),
    # 0 turns the reload off
    "heartbeat_dynamic_sync_ticks": (0, 10000, ("heartbeat_enabled",)),
    # a compose may run three rounds inside one tool call, so keep three times this under the tool time limit
    "a2ui_compose_timeout_seconds": (5, 300, ("a2ui_enabled", "a2ui_compose_enabled")),
    "a2ui_app_stale_after_s": (60, 604800, ("a2ui_enabled", "a2ui_compose_enabled")),
    # micro apps exist only through the composer
    "a2ui_page_cards_enabled": (None, None, ("a2ui_enabled",)),
    "a2ui_page_cards_ask_first": (None, None, ("a2ui_page_cards_enabled",)),
    "a2ui_max_live_pages": (1, 50, ("a2ui_page_cards_enabled",)),
    "a2ui_page_max_bytes": (1, 5000000, ("a2ui_page_cards_enabled",)),
    "a2ui_page_publish_timeout_seconds": (10, 900, ("a2ui_page_cards_enabled",)),
    "a2ui_max_live_apps": (1, 50, ("a2ui_enabled", "a2ui_compose_enabled")),
    "a2ui_push_timeout_seconds": (1, 120, ("a2ui_enabled", "a2ui_push_enabled")),
    "a2ui_outbox_replay_window": (1, 10000, ("a2ui_enabled",)),
    # 0 keeps closed cards
    "a2ui_surface_retention_days": (0, 3650, ("a2ui_enabled",)),
    "a2ui_outbox_nonlive_retention_hours": (1, 8760, ("a2ui_enabled",)),
    "companion_updates_telegram": (None, None, ("companion_chat_enabled",)),
    "companion_chat_enabled": (None, None, ("a2ui_enabled",)),
    "companion_proof_required": (None, None, ("a2ui_enabled",)),
}


def test_every_rows_bounds_and_parents_are_the_checked_ones():
    # mutant: a bound moved (a loop that spins at 0 s, a cap past what a turn holds) or a parent dropped or added. That
    # the bounds stay inside each field's own constraints is checked by test_settings_gate for every row.
    assert set(ROWS_5) == KEYS_5
    assert {k: (by(k).low, by(k).high, by(k).depends_on) for k in KEYS_5} == ROWS_5
    for key in (
        "subtask_cleanup_timeout_seconds",
        "inline_subtask_timeout",
        "schedule_check_interval",
        "dag_tick_interval",
        "goals_tick_seconds",
    ):
        assert ROWS_5[key][0] > 0, key


# ---- read spy ------------------------------------------------------------------------------------------------------

# Keys the run below cannot reach, each with why and the test of the code that reads it.
UNREACHED: dict[str, str] = {
    "goal_activity_enabled": "read by the goal routes, built only with goals on (test_goal_routes_activity)",
    "companion_updates_telegram": "checked for each delivery (test_owner_updates)",
    "companion_chat_enabled": "read by the owner chat, which the Telegram bot and the chat routes call (test_owner_chat)",
    "companion_proof_required": "read by the card and push routes (test_companion_proof)",
    "dag_fix_llm_timeout_seconds": "read when a failed step's fix is chosen inside a workflow round "
    "(test_f066_1_llm_dispatch)",
}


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


async def _two_waits(loop, holder, settings: Settings, key: str, new: float) -> list[float]:
    """Run a ``while self._running`` loop up to its second sleep, changing ``key`` at the first. A loop that reads the
    key at each wait asks for the new value the second time; a copy taken when it was built does not."""
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 1:
            spy._change(settings, key, new)
        else:
            holder._running = False

    with patch("asyncio.sleep", sleep):
        holder._running = True
        await loop()
    return waits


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
    await orchestrator._deliver_terminal_dags()


async def _background(db, settings: Settings, off: frozenset[str], agent: str) -> None:
    from nous.a2ui.compose import SurfaceComposer
    from nous.a2ui.push import PushService
    from nous.a2ui.service import SurfaceService
    from nous.a2ui.sources import _source_budget_seconds
    from nous.api.runner import AgentRunner
    from nous.api.tools import create_subtask_tools
    from nous.brain import continuation
    from nous.cognitive.layer import CognitiveLayer
    from nous.handlers.subtask_worker import SubtaskWorkerPool
    from nous.handlers.task_scheduler import TaskScheduler, _runs_due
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
        waits = await _two_waits(lambda: pool._worker_loop("w0"), pool, settings, "subtask_poll_interval", 3.0)
        assert waits[-1] == 3.0, waits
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
        scheduler = spy._build(lambda: TaskScheduler(MagicMock(), settings))
        scheduler._fire_due_tasks = AsyncMock(return_value=0)
        waits = await _two_waits(scheduler._check_loop, scheduler, settings, "schedule_check_interval", 45)
        assert waits[-1] == 45, waits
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
        waits = await _two_waits(hb._dag_loop, hb, settings, "dag_tick_interval", 17)
        assert waits[-1] == 17, waits
        if on("dag_enabled"):
            await _workflows(db, settings, agent)
    # the companion (main builds it under a2ui_enabled)
    if on("a2ui_enabled"):
        service = spy._build(lambda: SurfaceService(db, settings))
        await service.replay(0)
        await service.expire_sweep()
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
        if on("a2ui_page_cards_enabled"):
            from nous.a2ui import page_checks
            from nous.a2ui.page_publish import register_page_tool
            from nous.api.tools import ToolDispatcher

            dispatcher = ToolDispatcher()
            spy._build(lambda: register_page_tool(dispatcher, service, None))
            service._heart = SimpleNamespace(censors=SimpleNamespace(page_blocked=AsyncMock(return_value=False)))
            with (
                TemporaryDirectory() as workspace,
                patch.object(settings, "workspace_dir", workspace),
                patch.object(page_checks, "read_html", return_value="<html></html>"),
                patch.object(page_checks, "trial", AsyncMock()),
                patch.object(service, "push_built", AsyncMock(return_value="test")),
            ):
                result, error = await dispatcher.dispatch(
                    "publish_page", {"file_path": "demo.html", "title": "Demo", "summary": "Map", "reason": "Draw"}
                )
                assert not error, result
                await service._reconcile_cap("page")
        # micro apps (main builds the composer under a2ui_compose_enabled): a compose's time budget, its fallback
        # screen and the cap on open apps checked after it is pushed
        if on("a2ui_compose_enabled"):
            composer = spy._build(lambda: SurfaceComposer(MagicMock(), settings, MagicMock()))
            _source_budget_seconds(settings, for_compose=True)
            composer._fallback("spy", "now", [], {}, "agent", 1)
            # one compose round, with the time limit changed after the composer was built
            spy._change(settings, "a2ui_compose_timeout_seconds", 41)
            timeouts: list[float] = []

            async def wait_for(call: Any, timeout: float) -> str:
                call.close()
                timeouts.append(timeout)
                return "{}"

            with patch("asyncio.wait_for", wait_for):
                await composer._call_llm("spy")
            assert timeouts == [41.0], timeouts
            await service._reconcile_cap()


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
    for parent in sorted({p for s in CHECKED for p in s.depends_on}):
        reached = await _workload(db, frozenset({parent}))
        wrong = {s.key for s in CHECKED if s.key in seen and s.key in reached and parent in s.depends_on}
        assert not wrong, f"read although {parent} is off: {sorted(wrong)}"


# ---- the restart row ----------------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_a_saved_goal_round_reaches_the_tool_grants_built_after_the_first_load(db):
    """goals_tick_seconds is copied when the view of the goals' tool grants is built, which main does after the first
    load of the store (the gate's preload probe checks that order). A save after start waits for the next start."""
    from nous.goals.grants import GoalToolGrants
    from nous.storage.models import AutonomySetting, AutonomySettingLog
    from tests.test_settings_store import _insert, _store

    agent_id = f"test-settings-5-{uuid.uuid4().hex[:8]}"
    try:
        await _insert(db, agent_id, "goals_tick_seconds", 17, logged=17)
        settings, store = await _store(db, agent_id)
        # mutant: the first load skips restart rows, so the view is built with the server's value
        assert settings.goals_tick_seconds == 17
        assert GoalToolGrants(db, settings, commands=False)._tick_seconds == 17.0
        # mutant: a save after start sets the key in place
        assert await store.set_setting("goals_tick_seconds", 30, "owner") is True
        assert settings.goals_tick_seconds == 17 and store.restart_saved["goals_tick_seconds"] == 30
    finally:
        async with db.session() as session:
            for model in (AutonomySetting, AutonomySettingLog):
                await session.execute(delete(model).where(model.agent_id == agent_id))
            await session.commit()
