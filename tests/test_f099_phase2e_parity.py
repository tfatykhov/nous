"""F099 Phase 2e: on prod's exact flags (inbox, intentions and result memory ON, continuation OFF) nothing of 2e runs
before the flip commit. One file, so a reviewer reads the whole claim in one place."""

from __future__ import annotations

import ast
import inspect
import textwrap
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from f099_support import (
    ON,
    OWNER_HEADERS,
    env_factory,  # noqa: F401
    finish,
    inbox_rows,
    intention_of,
    make_root,
    make_subtask,
    runner_env,  # noqa: F401
)
from sqlalchemy import select
from starlette.applications import Starlette
from test_f099_phase2c_parity import PROD, NoDatabase, Untouchable

import nous.main as main
from nous.api import runner as runner_module
from nous.api.intention_routes import build_intention_routes
from nous.api.rest import create_app
from nous.brain import continuation
from nous.config import Settings
from nous.handlers.continuation_runner import ContinuationRunner
from nous.heart.result_reconciler import build_reconciler, repair_missing_results
from nous.storage.models import Intention

pytestmark = pytest.mark.postgres_only


async def _call(app, method, path, **kwargs) -> httpx.Response:
    kwargs["headers"] = {**OWNER_HEADERS, **kwargs.get("headers", {})}  # the owner routes require the secret
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nous") as client:
        return await client.request(method, path, **kwargs)


# ---- the store ---------------------------------------------------------------------------------------------


async def test_prods_writers_and_passes_never_reach_a_2e_store_path(env_factory, monkeypatch):  # noqa: F811  # PIN
    """Every 2e change to the store is behind the runner or behind ``continuation.enabled``. On prod's flags a
    subtask finishes, the reconciler ticks and the repair runs, and none of the changed functions is called."""

    def forbidden(name):
        async def raiser(*args, **kwargs):
            raise AssertionError(f"continuation.{name} ran on prod's flags")

        return raiser

    for name in (
        "record_result",
        "cancel_root",
        "close_cancelled_source",
        "end_hanging_root",
        "end_hanging_roots_after_close",
        "end_hanging_roots",
        "fail_attempt",
        "expire_roots",
        "stray_dag_ids",
        "stalled_approved_ids",
        "list_roots",
    ):
        monkeypatch.setattr(continuation, name, forbidden(name))
    env = await env_factory(**PROD, telegram_chat_id="4242")
    st = await make_subtask(env)  # a continue-policy subtask, spawned from chat
    await finish(env, st)
    assert await env.pool._record_inbox(st) in (True, False, None)  # the F098 writer, whatever it reports
    (row,) = await inbox_rows(env, st.id)
    assert row.channel == "telegram:8080" and row.delivered_at is None  # keyed by its channel, as in Phase 1
    assert (await intention_of(env, "subtask", st.id)).close_reason == "legacy"  # not 'delivered', not result_ready
    assert await repair_missing_results(env.db, env.heart.result_inbox, env.settings, limit=50) == 0
    reconciler = build_reconciler(env.db, env.heart.result_inbox, env.settings, continuation_wake=MagicMock())
    await reconciler.run_once()  # none of its passes touches a forbidden function


async def test_prods_rollback_finds_nothing_new(env_factory):  # noqa: F811  # PIN
    env = await env_factory(**ON, telegram_chat_id="4242")
    report = await continuation.rollback_at_startup(env.db, env.settings, telegram_push=None)
    assert report == continuation.RollbackReport(0, 0, 0, 0, 0)


async def test_a_new_intention_starts_with_no_failed_tokens(env_factory):  # noqa: F811  # PIN
    env = await env_factory(**PROD)
    root = await make_root(env)
    async with env.db.session() as s:
        row = (await s.execute(select(Intention).where(Intention.id == root.id))).scalar_one()
    assert row.failed_tokens == 0


def test_2e_added_one_migration_and_no_setting():  # PIN: changes when a later PR adds one on purpose
    migrations = sorted((Path(__file__).resolve().parents[1] / "sql" / "migrations").glob("*.sql"))
    assert migrations.pop().name == "185_night_questions.sql"
    assert migrations.pop().name == "184_later_news.sql"
    assert migrations.pop().name == "183_fact_shelf_life.sql"
    assert migrations.pop().name == "182_dreaming.sql"
    assert migrations.pop().name == "181_mcp_read_only_hint.sql"
    assert migrations.pop().name == "180_a2ui_pages.sql"
    assert migrations.pop().name == "179_command_keys.sql"
    assert migrations.pop().name == "178_gmail_check.sql"
    assert migrations.pop().name == "177_peers.sql"
    assert migrations.pop().name == "176_member_sharing.sql"
    assert migrations.pop().name == "175_goal_help.sql"
    assert migrations.pop().name == "174_goal_server.sql"
    assert migrations.pop().name == "173_usage_estimated.sql"
    assert migrations.pop().name == "172_browser_setup.sql"
    assert migrations.pop().name == "171_embedding_generations.sql"
    assert migrations.pop().name == "170_model_providers.sql"
    assert migrations.pop().name == "169_decision_model.sql"
    assert migrations.pop().name == "168_mail_receipts.sql"
    assert migrations.pop().name == "167_read_aloud.sql"
    assert migrations.pop().name == "166_action_checks.sql"
    assert migrations.pop().name == "165_owner_updates.sql"
    assert migrations.pop().name == "164_chat_uploads.sql"
    assert migrations.pop().name == "163_chat_files.sql"
    assert migrations.pop().name == "162_chat_steps.sql"
    assert migrations.pop().name == "161_device_chat_allowed.sql"
    assert migrations.pop().name == "160_chat_messages.sql"
    assert migrations.pop().name == "159_team_task_escalation.sql"
    assert migrations.pop().name == "158_goal_internet.sql"
    assert migrations.pop().name == "157_task_extensions.sql"
    assert migrations.pop().name == "156_automatic_approval.sql"
    assert migrations.pop().name == "155_permission_resume.sql"
    assert migrations.pop().name == "154_goal_review_coverage.sql"
    assert migrations.pop().name == "153_goal_review_attachments.sql"
    assert migrations.pop().name == "152_goal_review_flow.sql"
    assert migrations.pop().name == "151_team_task_difficulty.sql"
    assert migrations.pop().name == "150_goal_review_records.sql"
    assert migrations.pop().name == "149_team_task_keeps.sql"
    assert migrations.pop().name == "148_goal_made_repositories.sql"
    assert migrations.pop().name == "147_team_task_dropped.sql"
    assert migrations.pop().name == "146_goal_attachments.sql"
    assert migrations.pop().name == "145_commitments_close_before_fix.sql"
    assert migrations.pop().name == "144_goal_sandbox_merge.sql"
    assert migrations.pop().name == "143_telegram_delivery_per_root.sql"
    assert migrations.pop().name == "142_arrival_planning.sql"
    assert migrations.pop().name == "141_team_task_after.sql"
    assert migrations.pop().name == "140_telegram_goal_intake.sql"
    assert migrations.pop().name == "139_goal_standing_resources.sql"
    assert migrations.pop().name == "138_goal_team_formation.sql"
    assert migrations.pop().name == "137_provider_jobs.sql"
    assert migrations.pop().name == "136_telegram_media_evidence.sql"
    assert migrations.pop().name == "135_telegram_deliveries.sql"
    assert migrations.pop().name == "134_goal_delivery_rule.sql"
    assert migrations.pop().name == "133_team_task_relay.sql"
    assert migrations.pop().name == "132_sandbox_relay_claims.sql"
    assert migrations.pop().name == "131_sandbox_services.sql"
    assert migrations.pop().name == "130_mcp_file_operations.sql"
    assert migrations.pop().name == "129_mcp_team_artifact_limit.sql"
    assert migrations[-41].name == "087_task_scores.sql"  # task scores
    assert migrations[-40].name == "088_scorer_heartbeat.sql"  # scorer heartbeat
    assert migrations[-39].name == "089_dag_node_attempt_history.sql"  # a node reset archives the attempt
    assert migrations[-38].name == "090_check_audits.sql"  # the owner's sampled audits of completion checks
    assert migrations[-37].name == "091_schedule_policies.sql"  # F101 schedule concurrency and catch-up policies
    assert migrations[-36].name == "092_procedure_versions.sql"  # F102 procedure version history
    assert migrations[-35].name == "093_dag_wait_nodes.sql"  # typed waits for lineage DAGs
    assert migrations[-34].name == "094_fact_deactivation_reason.sql"  # why a fact went inactive
    assert migrations[-33].name == "095_edges_refines_relation.sql"  # the F027 refines edge relation
    assert migrations[-32].name == "096_profile_card.sql"  # the bounded profile card
    assert migrations[-31].name == "097_fact_temporal_columns.sql"  # fact event time and statement time
    assert migrations[-30].name == "098_fact_merged_reason_backfill.sql"  # 'merged' stamped on pre-094 merges
    assert migrations[-29].name == "099_memory_write_health_daily.sql"  # the daily memory write-health rollup
    assert migrations[-28].name == "100_tool_call_log.sql"  # F108 tool-call and turn records
    assert migrations[-27].name == "101_model_call_log.sql"  # F108 model-call and attempt records
    assert migrations[-26].name == "102_model_call_text.sql"  # F108 model-call text blocks and their refs
    assert migrations[-25].name == "103_tool_note.sql"  # F108 tool notes and the patterns closed to re-review
    assert migrations[-24].name == "104_tool_call_result_text.sql"  # F108 the full result of a tool call
    assert migrations[-23].name == "105_task_frame_keywords.sql"  # F110 task frame keywords
    assert migrations[-22].name == "106_turn_frame_reason.sql"  # F110 frame reason, critic frame and error flag
    assert migrations[-21].name == "107_commitments.sql"  # F111 obligation ledger and promise gate log
    assert migrations[-20].name == "108_commitments_watch_index.sql"  # F111 the overdue watcher's index
    assert migrations[-19].name == "109_mcp_client.sql"  # F112 the MCP client's servers and tools
    assert migrations[-18].name == "110_mcp_client_secrets.sql"  # F112 PR 2c the servers' sealed credentials
    assert migrations[-17].name == "111_mcp_servers_http_url.sql"  # F112 an http address for a listed host
    assert migrations[-16].name == "112_mcp_server_images.sql"  # F112 a server's images switch
    assert migrations[-15].name == "113_goals.sql"  # F114 goals, their sessions and the journal
    assert migrations[-14].name == "115_a2ui_devices.sql"  # paired companion devices
    assert migrations[-13].name == "116_autonomy_settings.sql"  # F115 the owner's autonomy settings
    assert migrations[-12].name == "117_goal_tool_grants.sql"  # F115 the tools the owner allowed one goal
    assert migrations[-11].name == "118_goal_commands_mode.sql"  # a goal whose tasks may run any command
    assert migrations[-10].name == "119_pending_resolutions.sql"  # F116 why a stale pending item stopped surfacing
    assert migrations[-9].name == "120_goal_pacing.sql"  # a goal that works once a day, from a time of day
    assert migrations[-8].name == "121_judge_verdicts.sql"  # F118 the outside judge's verdicts
    assert migrations[-7].name == "122_judge_second_settings.sql"  # F118 the owner's settings of the second judge
    assert migrations[-6].name == "123_entity_profile.sql"  # F119 per-entity profiles
    assert migrations[-5].name == "124_tool_loading_watch.sql"  # F120 what a watched model call would have left out
    assert migrations[-4].name == "125_entity_profile_owner_verdict.sql"  # F119 PR 2 the owner's verdict
    assert migrations[-3].name == "126_dag_node_worker_options.sql"  # F123 what a workflow step's worker may be given
    assert migrations[-2].name == "127_goal_teams.sql"  # a goal's team: its tasks, its log and its checks
    assert migrations[-1].name == "128_goal_sandbox.sql"  # F125 what a goal has of the sandbox
    assert not [name for name in Settings.model_fields if "cancel" in name or "failed_tokens" in name]


# ---- the runner, the view and the wiring ------------------------------------------------------------------------


def test_the_cancel_view_is_a_set_lookup_and_the_default_reads_nothing():  # PIN
    """`_authorize_tool_call` runs on every tool call of every lineage turn in prod: its added cost is one
    attribute read and one call. With no runner the call is a function that returns False; with one it is a set
    membership. Neither awaits, neither reads a row."""
    assert not inspect.iscoroutinefunction(ContinuationRunner.root_is_cancelled)
    tree = ast.parse(textwrap.dedent(inspect.getsource(ContinuationRunner.root_is_cancelled)))
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.Await)]
    assert runner_module._no_cancelled_roots(object()) is False
    # _authorize_tool_call asks the per-goal tool grant hook and runs these checks.
    assert "self._authorize_checks(" in inspect.getsource(runner_module.AgentRunner._authorize_tool_call)
    source = inspect.getsource(runner_module.AgentRunner._authorize_checks)
    strict_block = source.index("if ctx.authority == AUTHORITY_INTERNAL or ctx.kind")
    head = source[:strict_block]  # the new check comes before even the strict rule: the first thing it does
    assert "self._root_cancelled(ctx.root_intention_id)" in head


async def test_prods_flags_install_no_view_and_build_no_runner(monkeypatch):  # PIN
    """Even with the constant flipped (the flip commit), prod's flags build no runner, so no view is installed."""
    monkeypatch.setattr(continuation, "CONTINUATION_RUNNER_READY", True)
    agent_runner = MagicMock()
    untouched = {name: Untouchable() for name in ("database", "heart", "brain", "bus", "dispatcher")}
    built = await main._build_continuation_runner(Settings(_env_file=None, **PROD), runner=agent_runner, **untouched)
    assert built is None
    agent_runner.set_cancelled_roots.assert_not_called()


async def test_a_built_runner_installs_its_view_and_loads_it_before_anything_runs(runner_env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(continuation, "CONTINUATION_RUNNER_READY", True)
    env = await runner_env()
    agent_runner = MagicMock()
    order = []
    agent_runner.set_cancelled_roots.side_effect = lambda view: order.append(("view", view))
    real = ContinuationRunner.load_cancelled_roots

    async def load(self):
        order.append(("load", None))
        return await real(self)

    monkeypatch.setattr(ContinuationRunner, "load_cancelled_roots", load)
    built = await main._build_continuation_runner(
        env.settings,
        database=env.db,
        runner=agent_runner,
        heart=env.heart,
        brain=env.brain,
        bus=None,
        dispatcher=env.dispatcher,
    )
    assert [kind for kind, _ in order] == ["view", "load"]
    assert order[0][1] == built.root_is_cancelled and built._task is None  # wired, loaded, not started


async def test_a_view_that_cannot_be_loaded_does_not_fail_the_build(runner_env, monkeypatch, caplog):  # noqa: F811
    """N2 of the plan review: `start()` loads the view again and every sweep refreshes it, so a transient error in
    the first load is a warning, never a failed `create_components`."""
    monkeypatch.setattr(continuation, "CONTINUATION_RUNNER_READY", True)
    env = await runner_env()
    agent_runner = MagicMock()

    async def failing(self):
        raise RuntimeError("the database blinked")

    monkeypatch.setattr(ContinuationRunner, "load_cancelled_roots", failing)
    built = await main._build_continuation_runner(
        env.settings,
        database=env.db,
        runner=agent_runner,
        heart=env.heart,
        brain=env.brain,
        bus=None,
        dispatcher=env.dispatcher,
    )
    assert isinstance(built, ContinuationRunner)
    agent_runner.set_cancelled_roots.assert_called_once_with(built.root_is_cancelled)
    assert "could not load the cancelled roots" in caplog.text


def test_main_binds_the_orchestrators_cancel_where_the_orchestrator_exists():  # PIN
    source = inspect.getsource(main.create_components)
    bound = source.index("continuation_runner.set_cancel_dag(dag_orchestrator.cancel_dag)")
    assert source.index("dag_orchestrator = DAGOrchestrator(") < bound
    assert source.rindex("if continuation_runner is not None:", 0, bound) > source.index(
        "dag_orchestrator = DAGOrchestrator("
    )


async def test_an_inert_runner_runs_none_of_the_2e_sweep_on_prods_flags():  # PIN
    settings = Settings(_env_file=None, telegram_bot_token="test-token", **PROD)
    db = NoDatabase()
    runner = ContinuationRunner(
        database=db, settings=settings, runner=Untouchable(), heart=Untouchable(), brain=Untouchable()
    )
    await runner.run_once()
    await runner.start()
    assert db.sessions == 0 and runner._cancelled == set() and runner._push_task is None
    assert not runner.root_is_cancelled(uuid.uuid4())


# ---- REST ---------------------------------------------------------------------------------------------------------


async def test_the_new_routes_on_prods_flags_answer_empty_503_and_404_and_change_nothing(env_factory):  # noqa: F811  # PIN
    env = await env_factory(**PROD)
    root = await make_root(env)  # a Phase 1 root exists in prod
    app = Starlette(routes=build_intention_routes(database=env.db, settings=env.settings, continuation_runner=None))
    listed = await _call(app, "GET", "/intentions")
    assert (listed.status_code, listed.json()) == (200, {"roots": [], "continuation": False})
    assert (await _call(app, "POST", f"/intentions/{root.id}/cancel", json={})).status_code == 503
    assert (await _call(app, "POST", f"/intentions/{'ab' * 16}/cancel", json={})).status_code == 404
    fresh = await intention_of(env, "subtask", root.source_id)
    assert (fresh.state, fresh.root_cancelled_at) == ("pending", None)


async def test_the_new_routes_read_no_row_to_answer_the_list_on_prods_flags(env_factory):  # noqa: F811  # PIN
    env = await env_factory(**PROD)
    app = Starlette(
        routes=build_intention_routes(database=NoDatabase(), settings=env.settings, continuation_runner=None)
    )
    assert (await _call(app, "GET", "/intentions?state=all&limit=100")).json() == {"roots": [], "continuation": False}


def test_create_app_mounts_the_new_routes_and_keeps_the_old_ones():
    settings = Settings(_env_file=None, **PROD)
    app = create_app(MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock(), settings)
    paths = {getattr(route, "path", None) for route in app.routes}
    assert {"/intentions", "/intentions/{root_id}/cancel", "/intentions/proposals"} <= paths
    assert {"/chat", "/status", "/decisions", "/subtasks/{id}", "/schedules"} <= paths  # nothing was displaced


def test_a_cancel_is_not_a_tool():  # PIN: Review Focus 1
    from nous.api.tool_classes import TOOL_CLASSES

    for name in ("cancel_root", "cancel_intention", "intentions", "list_intentions"):
        assert name not in TOOL_CLASSES
    source = inspect.getsource(main.create_components)
    assert 'register("cancel_root"' not in source and "register('cancel_root'" not in source
