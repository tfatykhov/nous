"""What a coordinator (a decision turn of a team's session) may call: exactly one set of the registered tools, in every
enforcement mode, whatever its goal's grants say; where it may write; what it may cancel and propose."""

from __future__ import annotations

import itertools
import uuid
from types import SimpleNamespace

import pytest
from f099_support import claim as claim_root
from f099_support import (  # noqa: F401
    env_factory,
    make_child,
    make_root,
    make_subtask,
    register_send_email,
    runner_env,
    stage,
)
from goals_support import active, first_result, reset_goal_report_channel, started  # noqa: F401
from sqlalchemy import update
from team_support import team_session, team_task, team_world

from nous.api import tool_classes, tool_policy
from nous.api.execution_context import ExecutionContext
from nous.api.runner import AgentRunner
from nous.api.tool_classes import TOOL_CLASSES, ToolClass
from nous.api.tools import ToolDispatcher
from nous.autonomy import tool_guard
from nous.autonomy.tool_guard import ToolGuard
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.config import Settings
from nous.handlers.continuation_runner import ArrivalState, make_propose_action_executor
from nous.storage.models import IntentionProposal

ROOT = uuid.UUID(int=7)
MCP = "mcp__notes__search"
MODES = ("off", "warn", "enforce")
# The per-turn extra tools are handed over by the caller and never registered.
NEVER_REGISTERED = tool_policy.INTERNAL_ONLY_EXTRA_TOOLS | {"submit_final_report"}
REGISTERED = sorted((set(TOOL_CLASSES) - NEVER_REGISTERED) | {MCP, "nobody_classified_this"})
COORDINATOR_TOOLS = {
    "cache_retrieve",
    "cancel_task",
    "commit",
    "db_query",
    "get_procedure",
    "ingest_document",
    "learn_fact",
    "list_decisions",
    "list_tasks",
    "read_file",
    "recall_deep",
    "record_decision",
    "write_file",
}
SENDS = {"send_email", "send_file"}


def ctx(**over) -> ExecutionContext:
    values = {
        "kind": "continuation",
        "authority": AUTHORITY_INTERNAL,
        "intention_id": ROOT,
        "root_intention_id": ROOT,
        "session_id": f"intent-{ROOT}",
        "coordinator": True,
        **over,
    }
    return ExecutionContext(**values)


@pytest.fixture
def runner(tmp_path):
    """A real AgentRunner with every classified tool, an MCP tool and an unclassified one registered, the lineage shell
    on, and a goal whose grants lift every tool."""
    settings = Settings(
        _env_file=None,
        ANTHROPIC_API_KEY="test-key",
        agent_id="coordinator-tools",
        workspace_dir=str(tmp_path),
        f026_persistence_enabled=False,
        f099_lineage_shell=True,
        telegram_chat_id="4242",
    )
    dispatcher = ToolDispatcher()

    async def handler(**_kw):
        raise AssertionError("a tool ran")

    for name in REGISTERED:
        dispatcher.register(name, handler, {"type": "object", "properties": {}, "description": name})
    tool_classes.note_mcp_tool(MCP, background=True)
    made = AgentRunner(SimpleNamespace(), None, SimpleNamespace(), settings)
    made.set_dispatcher(dispatcher)
    made.set_goal_lift(lambda _ctx, _name: True, lambda _ctx, _name: None)
    made.set_goal_commands(lambda _ctx: object())
    tool_guard.install(ToolGuard(denied=frozenset(), locked=frozenset(), hold_all=False))
    yield made
    tool_classes.forget_mcp_tool(MCP)


def offered(runner, context) -> set[str]:
    tools = runner._offered_tools(context, "task", is_subtask=False, tool_filter=None, refuse_active=False)
    return {tool["name"] for tool in tools}


@pytest.mark.parametrize(("offered_mode", "policy_mode"), itertools.product(MODES, MODES))
@pytest.mark.parametrize("owner_sends", ["off", "on"])
def test_a_coordinator_is_offered_and_may_call_exactly_one_set(runner, offered_mode, policy_mode, owner_sends):
    runner._settings.tool_offered_set_enforcement_mode = offered_mode
    runner._settings.tool_context_policy_mode = policy_mode
    runner._settings._owner_sends_mode = owner_sends
    expected = COORDINATOR_TOOLS | (SENDS if owner_sends == "on" else set())
    assert offered(runner, ctx()) == expected
    arguments = {
        "cancel_task": {"task_id": str(uuid.uuid4())},
        "write_file": {"path": f"intentions/{ROOT}/plan.md", "content": "x"},
    }

    def allowed(names: frozenset[str]) -> set[str]:
        return {
            name
            for name in REGISTERED
            if runner._authorize_tool_call(ctx(), name, names, None, arguments.get(name, {})) is None
        }

    assert allowed(frozenset(expected)) == COORDINATOR_TOOLS  # a send with no arguments is not a send to the owner
    # The floor does not rest on what the turn was offered.
    out_or_starts = {name for name in REGISTERED if not tool_policy.coordinator_allows(name)}
    assert {"web_search", "web_fetch", "bash", "run_python", "spawn_task", "schedule_task", MCP} <= out_or_starts
    assert not allowed(frozenset(REGISTERED)) & out_or_starts


@pytest.mark.parametrize(
    ("cls", "allowed"),
    [
        (ToolClass("none", reads_private=True, sends_out=False), True),
        (ToolClass("none", reads_private=True, sends_out=True), False),
        (ToolClass("none", reads_private=True), False),  # it does not say whether it sends out
        (ToolClass("write", spawns=True, reads_private=False, sends_out=False), False),
        (None, False),
    ],
)
def test_the_rule_reads_what_a_tools_class_says(monkeypatch, cls, allowed):
    monkeypatch.setattr(tool_policy, "tool_class", lambda name: cls)
    assert tool_policy.coordinator_allows("a_new_tool") is allowed


def test_another_decision_turn_is_offered_what_it_was(runner):
    plain = offered(runner, ctx(coordinator=False))
    assert COORDINATOR_TOOLS < plain
    assert {"web_search", "web_fetch", "spawn_task", "dag_create", "bash", MCP} <= plain


def test_a_goals_grants_and_its_any_command_mode_change_nothing(runner):
    assert runner._lifted(ctx(coordinator=False), "send_email") is True
    assert runner._lifted(ctx(), "send_email") is False
    assert runner._commands_lift(ctx(), "bash") is False
    lapsed = runner._lift_at_dispatch(ctx(), "send_email", {"to": "a@example.com"}, lifted=True, commands=True)
    assert lapsed[0] is not None and lapsed[1:] == (False, False)


def test_a_send_goes_to_the_owner_only(runner):
    runner._settings._owner_sends_mode = "on"
    runner._settings._owner_addresses = ("me@example.com",)
    names = frozenset(offered(runner, ctx()))

    def refusal(to):
        return runner._authorize_tool_call(ctx(), "send_email", names, None, {"to": to, "subject": "s", "body": "b"})

    assert refusal("me@example.com") is None
    assert refusal("other@example.com") is not None
    assert refusal(["me@example.com", "other@example.com"]) is not None


def test_the_words_of_the_refusal_name_the_member(runner):
    refusal = runner._authorize_tool_call(ctx(), "web_search", frozenset(REGISTERED), None, {"query": "x"})
    assert refusal.code == "internal_only" and "member" in refusal.text


# ---- where it may write ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        ("intentions/{root}/plan.md", True),
        ("intentions/{root}/notes/a.md", True),
        ("intentions/{root}/tasks/1/report.md", False),
        ("intentions/{root}/tasks", False),
        ("intentions/{root}/notes/../tasks/1/x.md", False),
        ("intentions/{other}/plan.md", False),
        ("claude-jobs/prompts/a.md", False),
        ("shared/a.md", False),
        ("plan.md", False),
    ],
)
def test_a_coordinator_writes_into_its_sessions_folder_and_not_below_its_tasks(tmp_path, path, allowed):
    other = uuid.UUID(int=8)
    target = path.format(root=ROOT, other=other)
    (tmp_path / "shared").mkdir()

    def may(context):
        return tool_policy._write_path_allowed(
            context, {"path": target}, str(tmp_path), lineage_shell=True, extra_write_dirs=["shared"]
        )

    assert may(ctx()) is allowed
    if "tasks" in path or "claude-jobs" in path or path.startswith("shared"):
        assert may(ctx(coordinator=False)) is True  # another decision turn writes there as before


# ---- what it may cancel ------------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_a_coordinator_cancels_the_run_of_its_own_sessions_task_and_nothing_else(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    goal, root, row = await team_session(w)
    mine, lineage = await make_child(w.env, root), await make_child(w.env, root)
    foreign = await make_root(w.env)
    async with w.db.session() as s:
        s.add(team_task(w, goal, row, uuid.UUID(mine.source_id), 1))
        await s.commit()
    context = ctx(intention_id=root.id, root_intention_id=root.id)

    async def cancel(source_id, coordinator=True):
        c = context if coordinator else ctx(coordinator=False, intention_id=root.id, root_intention_id=root.id)
        text, is_error = await w.env.dispatcher.dispatch("cancel_task", {"task_id": source_id}, context=c)
        return text, is_error

    for other in (lineage.source_id, foreign.source_id, str(uuid.uuid4())):
        text, is_error = await cancel(other)
        assert is_error, text
    text, is_error = await cancel(mine.source_id)
    assert not is_error and text.endswith("cancelled. No result will come for it.")
    text, is_error = await cancel(lineage.source_id, coordinator=False)  # another decision turn, as before
    assert not is_error and text.endswith("cancelled.")


@pytest.mark.postgres_only
async def test_a_run_of_another_session_is_not_the_coordinators(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    goal, root, row = await team_session(w)
    run = await make_child(w.env, root)
    async with w.db.session() as s:
        s.add(team_task(w, goal, row, uuid.UUID(run.source_id), 1, root_id=uuid.uuid4()))
        await s.commit()
    text, is_error = await w.env.dispatcher.dispatch(
        "cancel_task",
        {"task_id": run.source_id},
        context=ctx(intention_id=root.id, root_intention_id=root.id),
    )
    assert is_error, text


# ---- what it may propose -----------------------------------------------------------------------------------------


async def _propose(runner, tool, context, arguments=None):
    state = ArrivalState()
    staged = []

    async def stage_one(name, args, rationale):
        staged.append(name)
        return uuid.uuid4()

    propose = make_propose_action_executor(
        state,
        ctx=context,
        dispatcher=runner._dispatcher,
        stage=stage_one,
        lineage_shell=True,
        settings=runner._settings,
    )
    text, is_error = await propose(tool=tool, arguments=arguments or {}, rationale="why")
    return text, is_error, staged


@pytest.mark.parametrize(
    "tool",
    ["schedule_task", "heartbeat_check_create", "heartbeat_check_manage", "dag_manage", "dag_create", "spawn_task"]
    + ["spawn_sync", "compose_surface"],
)
async def test_a_coordinator_proposes_nothing_that_starts_work(runner, tool):
    text, is_error, staged = await _propose(runner, tool, ctx())
    assert is_error and not staged and "goal with a team" in text


@pytest.mark.parametrize("tool", ["web_search", "web_fetch"])
async def test_a_members_tool_is_given_to_a_member(runner, tool):
    text, is_error, staged = await _propose(runner, tool, ctx())
    assert is_error and not staged and "give that work to a member" in text


@pytest.mark.parametrize("tool", ["bash", "run_python"])
async def test_code_is_not_proposed(runner, tool):
    text, is_error, staged = await _propose(runner, tool, ctx(), {"command": "ls"} if tool == "bash" else {})
    assert is_error and not staged and "no place to run it" in text


async def test_what_it_may_call_itself_is_not_a_proposal_and_what_the_owner_may_allow_is(runner):
    text, is_error, staged = await _propose(runner, "learn_fact", ctx())
    assert is_error and "call it yourself" in text
    for tool in (MCP, "send_email", "browser_task"):
        text, is_error, staged = await _propose(runner, tool, ctx())
        assert not is_error and staged == [tool], text


async def test_another_decision_turn_proposes_as_before(runner):
    plain = ctx(coordinator=False)
    assert (await _propose(runner, "schedule_task", plain))[2] == ["schedule_task"]
    assert "call it yourself" in (await _propose(runner, "web_search", plain))[0]
    assert (await _propose(runner, "run_python", plain))[2] == ["run_python"]


async def _approved(w, root, tool):
    """A proposal of ``tool`` under ``root``'s claim, published and approved."""
    got = await claim_root(w.env, root.id)
    proposal_id = await stage(w.env, got, tool=tool, arguments={})
    async with w.db.session() as s:
        await s.execute(update(IntentionProposal).where(IntentionProposal.id == proposal_id).values(state="approved"))
        await s.commit()
    return proposal_id


@pytest.mark.postgres_only
@pytest.mark.parametrize("team", [True, False])
async def test_an_approved_call_that_starts_work_ends_for_a_team_and_runs_for_another_goal(runner_env, team):  # noqa: F811
    w = await team_world(runner_env, request_checks_mode="off")
    calls = []

    async def schedule_task(**kwargs):
        calls.append(kwargs)
        return {"content": [{"type": "text", "text": "Scheduled."}]}

    w.env.dispatcher.register("schedule_task", schedule_task, {"type": "object", "properties": {}, "description": "d"})
    goal = await active(w, team=team)
    root, _row = await started(w, goal)
    await first_result(w, root)
    done = await w.cont.execute_approved_proposal(await _approved(w, root, "schedule_task"))
    assert done.state == ("failed" if team else "executed")
    assert len(calls) == (0 if team else 1)
    async with w.db.session() as s:
        kept = await s.get(IntentionProposal, done.proposal_id)
    assert ("goal with a team" in (kept.error or "")) is team


@pytest.mark.postgres_only
async def test_an_approved_call_of_a_team_that_starts_nothing_runs(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    calls = register_send_email(w.env)
    _goal, root, _row = await team_session(w)
    await first_result(w, root)
    got = await claim_root(w.env, root.id)
    proposal_id = await stage(w.env, got)
    async with w.db.session() as s:
        await s.execute(update(IntentionProposal).where(IntentionProposal.id == proposal_id).values(state="approved"))
        await s.commit()
    done = await w.cont.execute_approved_proposal(proposal_id)
    assert done.state == "executed" and len(calls) == 1
