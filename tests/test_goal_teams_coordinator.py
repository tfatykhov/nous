"""What a coordinator (a decision turn of a team's session) may call: exactly one set of the registered tools, in every
enforcement mode, to which its goal's grants add the two sends only; where it may write; what it may cancel and
propose."""

from __future__ import annotations

import asyncio
import itertools
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from f099_support import claim as claim_root
from f099_support import (  # noqa: F401
    commit_ask,
    env_factory,
    make_child,
    make_root,
    make_subtask,
    register_send_email,
    runner_env,
    stage,
    use,
)
from goals_support import active, first_result, reset_goal_report_channel, started  # noqa: F401
from sqlalchemy import update
from team_support import team_session, team_task, team_world

from nous.api import tool_classes, tool_policy
from nous.api.builtin_tools import register_builtin_tools
from nous.api.execution_context import ExecutionContext
from nous.api.runner import AgentRunner
from nous.api.tool_classes import TOOL_CLASSES, ToolClass
from nous.api.tools import ToolDispatcher
from nous.autonomy import tool_guard
from nous.autonomy.tool_guard import ToolGuard
from nous.brain import continuation
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.config import Settings
from nous.handlers.continuation_runner import ArrivalState, make_propose_action_executor
from nous.storage.models import IntentionProposal

ROOT = uuid.UUID(int=7)
MCP = "mcp__notes__search"
MODES = ("off", "warn", "enforce")
# The per-turn extra tools are handed over by the caller and never registered.
NEVER_REGISTERED = tool_policy.INTERNAL_ONLY_EXTRA_TOOLS | {
    "submit_final_report",
    "show_chart",
    "show_web_media",
    "ask_with_card",
}
REGISTERED = sorted((set(TOOL_CLASSES) - NEVER_REGISTERED) | {MCP, "nobody_classified_this"})
COORDINATOR_TOOLS = {
    "cache_retrieve",
    "cancel_task",
    "commit",
    "commitment_close",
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
PROPOSED = SENDS | {"browser_task", MCP}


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
    runner.set_goal_lift(lambda _ctx, name: name not in SENDS, lambda _ctx, _name: None)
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


def test_a_goals_grants_lift_the_two_sends_for_it_and_its_any_command_mode_changes_nothing(runner):
    assert {name for name in REGISTERED if runner._lifted(ctx(), name)} == SENDS
    assert {name for name in REGISTERED if runner._lifted(ctx(coordinator=False), name)} == set(REGISTERED)
    assert offered(runner, ctx()) == COORDINATOR_TOOLS | SENDS
    assert runner._commands_lift(ctx(), "bash") is False


def test_an_allowed_send_is_held_to_the_rules_of_any_goals_and_asked_again_before_it_goes(runner, tmp_path):
    names = frozenset(offered(runner, ctx()))
    mail = {"to": "friend@example.com", "subject": "s", "body": "b"}
    own = tmp_path / "intentions" / str(ROOT) / "a.md"
    other = tmp_path / "b.md"
    for path in (own, other):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("text")

    def refusal(tool, arguments):
        mine, _ended, _c = runner._authorize_lifted(ctx(), tool, names, None, arguments)
        plain, _ended, _c = runner._authorize_lifted(ctx(coordinator=False), tool, names, None, arguments)
        assert (mine and mine.code) == (plain and plain.code)  # exactly as a turn of a goal without a team
        return mine

    assert refusal("send_email", mail) is None
    assert refusal("send_email", {**mail, "attachments": [str(own)]}) is None
    assert refusal("send_email", {**mail, "attachments": [str(other)]}) is not None
    assert refusal("send_file", {"file_path": str(own)}) is None
    assert refusal("send_file", {"file_path": str(own), "cleanup": True}) is not None
    assert runner._lift_at_dispatch(ctx(), "send_email", mail, lifted=True, commands=False)[0] is None
    runner.set_goal_lift(lambda _ctx, _name: False, lambda _ctx, _name: None)
    ended = runner._lift_at_dispatch(ctx(), "send_email", mail, lifted=True, commands=False)
    assert "no longer allowed" in ended[0] and ended[1:] == (False, False)
    assert refusal("send_email", mail) is not None


def test_a_send_goes_to_the_owner_only_without_an_allowance_of_the_goal(runner):
    runner.set_goal_lift(lambda _ctx, _name: False, lambda _ctx, _name: None)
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
        ("intentions/{root}/TASKS/1/x.md", False),
        ("intentions/{root}/.hidden/a.md", False),
        ("intentions/{root}", False),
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


async def test_the_tool_asks_the_same_rule_again_at_the_write(tmp_path):
    settings = Settings(_env_file=None, ANTHROPIC_API_KEY="test-key", workspace_dir=str(tmp_path))
    dispatcher = ToolDispatcher()
    register_builtin_tools(dispatcher, settings)

    async def write(path, context):
        arguments = {"path": path, "content": "x"}
        return await dispatcher.dispatch("write_file", arguments, context=context)

    base = f"intentions/{ROOT}"
    for path, context, refused in (
        (f"{base}/plan.md", ctx(), False),
        (f"{base}/tasks/1/report.md", ctx(), True),
        ("plan.md", ctx(), True),
        (f"{base}/tasks/1/report.md", ctx(coordinator=False), False),
    ):
        text, is_error = await write(path, context)
        assert is_error is refused, (path, text)
        assert (tmp_path / path).exists() is not refused
        (tmp_path / path).unlink(missing_ok=True)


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


async def test_a_coordinator_proposes_exactly_the_tools_a_goal_may_be_given(runner):
    """Every registered tool: staged iff ``grant_refusal`` accepts it, and the ones it accepts are these."""
    staged = set()
    for tool in REGISTERED:
        text, is_error, one = await _propose(runner, tool, ctx(), {"command": "ls"} if tool == "bash" else {})
        assert is_error is not bool(one), (tool, text)
        assert bool(one) is (tool_policy.grant_refusal(tool) is None), (tool, text)
        staged |= set(one)
    assert staged == PROPOSED


@pytest.mark.parametrize(
    ("tool", "words"),
    [
        ("bash", "its members run them in the sandbox"),
        ("run_python", "its members run them in the sandbox"),
        ("schedule_task", "cannot plan later runs yet"),
        ("heartbeat_check_create", "cannot plan later runs yet"),
        ("heartbeat_check_manage", "cannot plan later runs yet"),
        ("spawn_task", "give this to a member"),
        ("dag_create", "give this to a member"),
        ("spawn_sync", "give this to a member"),
        ("web_search", "give this to a member"),
        ("web_fetch", "give this to a member"),
        ("learn_fact", "call it yourself"),
        ("read_file", "call it yourself"),
        ("learn_skill", "learn_skill is not proposed"),
        ("create_censor", "create_censor is not proposed"),
        ("store_identity", "store_identity is not proposed"),
        ("complete_initiation", "complete_initiation is not proposed"),
        ("resolve_decisions", "resolve_decisions is not proposed"),
        ("push_surface", "push_surface is not proposed"),
        ("dag_manage", "dag_manage is not proposed"),
        ("compose_surface", "compose_surface is not proposed"),
        ("nobody_classified_this", "nobody_classified_this is not proposed"),
    ],
)
async def test_the_words_of_a_refused_proposal_say_what_to_do(runner, tool, words):
    text, is_error, staged = await _propose(runner, tool, ctx(), {"command": "ls"} if tool == "bash" else {})
    assert is_error and not staged and words in text


async def test_another_decision_turn_proposes_as_before(runner):
    plain = ctx(coordinator=False)
    staged = set()
    for tool in REGISTERED:
        text, _is_error, one = await _propose(runner, tool, plain, {"command": "ls"} if tool == "bash" else {})
        assert "with a team" not in text and "member" not in text
        staged |= set(one)
    assert staged == PROPOSED | {
        "complete_initiation",
        "compose_surface",
        "publish_page",
        "create_censor",
        "dag_manage",
        "heartbeat_check_manage",
        "learn_skill",
        "nobody_classified_this",
        "push_surface",
        "resolve_decisions",
        "run_python",
        "schedule_task",
        "store_identity",
    }
    assert "call it yourself" in (await _propose(runner, "web_search", plain))[0]
    assert (await _propose(runner, "bash", plain, {"command": "curl example.com"}))[2] == ["bash"]


async def _approved(w, root, tool):
    """A proposal of ``tool`` under ``root``'s claim, published and approved."""
    got = await claim_root(w.env, root.id)
    proposal_id = await stage(w.env, got, tool=tool, arguments={})
    async with w.db.session() as s:
        await s.execute(update(IntentionProposal).where(IntentionProposal.id == proposal_id).values(state="approved"))
        await s.commit()
    return proposal_id


def _record(w, monkeypatch) -> list[str]:
    """Every registered tool is registered, and the names the dispatcher is asked to run are recorded."""
    ran: list[str] = []

    async def handler(**_kw):
        return {"content": [{"type": "text", "text": "done"}]}

    for name in REGISTERED:
        w.env.dispatcher.register(name, handler, {"type": "object", "properties": {}, "description": name})
    real = w.env.dispatcher.dispatch

    async def dispatch(name, *args, **kwargs):
        ran.append(name)
        return await real(name, *args, **kwargs)

    monkeypatch.setattr(w.env.dispatcher, "dispatch", dispatch)
    return ran


async def _as(w, proposal_id, tool: str, state: str = "approved") -> None:
    """The stored proposal is one of ``tool`` in ``state``, as if it had been staged and decided so."""
    values = {"tool": tool, "arguments": {}, "state": state, "error": None, "result": None}
    async with w.db.session() as s:
        await s.execute(update(IntentionProposal).where(IntentionProposal.id == proposal_id).values(**values))
        await s.commit()


@pytest.mark.postgres_only
@pytest.mark.parametrize("team", [True, False])
async def test_an_approved_call_is_held_to_the_same_rule_for_a_team_and_to_none_for_another_goal(
    runner_env,  # noqa: F811
    monkeypatch,
    team,
):
    """Every registered tool: a team's call that could not be proposed is ended, and the dispatcher is not asked."""
    w = await team_world(runner_env, request_checks_mode="off")
    ran = _record(w, monkeypatch)
    tool_classes.note_mcp_tool(MCP, background=True)
    goal = await active(w, team=team)
    root, _row = await started(w, goal)
    await first_result(w, root)
    proposal_id = await _approved(w, root, "send_file")
    for tool in REGISTERED:
        await _as(w, proposal_id, tool)
        ran.clear()
        done = await w.cont.execute_approved_proposal(proposal_id)
        async with w.db.session() as s:
            kept = await s.get(IntentionProposal, proposal_id)
        if team and tool_policy.grant_refusal(tool) is not None:
            assert (done.state, ran) == ("failed", []), tool
            assert kept.error == f"{tool_policy.team_proposal_refusal(tool)}; it was NOT run"
        else:
            assert "NOT run" not in (kept.error or ""), (tool, kept.error)
            assert ran == [tool] or not team, (tool, kept.error)
            if tool in {"bash", "run_python", "schedule_task", *PROPOSED}:
                assert ran == [tool], (tool, kept.error)
    tool_classes.forget_mcp_tool(MCP)


@pytest.mark.postgres_only
@pytest.mark.parametrize("tool", ["bash", "run_python", "schedule_task"])
@pytest.mark.parametrize("way", ["decided", "card", "sweep", "a step below the root"])
async def test_no_way_an_approved_call_arrives_runs_it(runner_env, monkeypatch, tool, way):  # noqa: F811
    w = await team_world(runner_env, request_checks_mode="off")
    ran = _record(w, monkeypatch)
    _goal, root, _row = await team_session(w)
    await first_result(w, root)
    got = await claim_root(w.env, root.id)
    proposal_id = await stage(w.env, got, tool=tool, arguments={})
    if way == "a step below the root":
        child = await make_child(w.env, root)
        async with w.db.session() as s:
            await s.execute(
                update(IntentionProposal).where(IntentionProposal.id == proposal_id).values(intention_id=child.id)
            )
            await s.commit()
    await commit_ask(w.env, got)
    await _as(w, proposal_id, tool, state="pending")
    if way == "sweep":
        await _as(w, proposal_id, tool)
        monkeypatch.setattr(continuation, "stalled_approved_ids", AsyncMock(return_value=[proposal_id]))
        assert await w.cont._resume_approved() == 1
    else:
        await w.cont.decide_proposal(proposal_id, approve=True, actor="owner", wait=way != "card")
    await asyncio.gather(*list(w.cont._executing))
    async with w.db.session() as s:
        kept = await s.get(IntentionProposal, proposal_id)
    assert (kept.state, ran) == ("failed", []) and kept.error.endswith("it was NOT run")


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


@pytest.mark.postgres_only
@pytest.mark.parametrize("team", [True, False])
async def test_a_read_that_fails_takes_the_claim_back_and_the_call_runs_at_the_next_try(
    runner_env,  # noqa: F811
    monkeypatch,
    team,
):
    """Whether the root is a team's is read in the claim's own transaction: nothing is known to be in doubt."""
    w = await team_world(runner_env, request_checks_mode="off")
    ran = _record(w, monkeypatch)
    goal = await active(w, team=team)
    root, _row = await started(w, goal)
    await first_result(w, root)
    proposal_id = await _approved(w, root, "schedule_task")

    async def broken(*_args):
        raise RuntimeError("no database")

    with monkeypatch.context() as patched:
        patched.setattr(type(w.cont), "_is_team_root", broken)
        with pytest.raises(RuntimeError):
            await w.cont.execute_approved_proposal(proposal_id)
    async with w.db.session() as s:
        kept = await s.get(IntentionProposal, proposal_id)
    assert (kept.state, kept.error, ran) == ("approved", None, [])
    done = await w.cont.execute_approved_proposal(proposal_id)
    assert (done.state, ran) == (("failed", []) if team else ("executed", ["schedule_task"]))


@pytest.mark.postgres_only
async def test_a_call_that_may_be_proposed_is_not_looked_up(runner_env, monkeypatch):  # noqa: F811
    w = await team_world(runner_env)
    register_send_email(w.env)
    _goal, root, _row = await team_session(w)
    await first_result(w, root)
    got = await claim_root(w.env, root.id)
    proposal_id = await stage(w.env, got)
    async with w.db.session() as s:
        await s.execute(update(IntentionProposal).where(IntentionProposal.id == proposal_id).values(state="approved"))
        await s.commit()

    async def refuse(*_args):
        raise AssertionError("looked up")

    monkeypatch.setattr(type(w.cont), "_is_team_root", refuse)
    assert (await w.cont.execute_approved_proposal(proposal_id)).state == "executed"


@pytest.mark.postgres_only
async def test_the_turns_own_tools_are_described_as_a_coordinator_may_use_them(runner_env):  # noqa: F811
    drop = {"decision": "drop", "note": "Done.", "progress": True, "confidence": 0.8}
    w = await team_world(runner_env, [use("resolve_intention", **drop)], [use("resolve_intention", **drop)])
    _goal, root, _row = await team_session(w)
    plain, _row = await started(w, await active(w, title="No team"))
    for r in (root, plain):
        await first_result(w, r)
        await w.cont.run_arrival(r.id)
    team, other = ({tool["name"]: str(tool) for tool in call["tools"]} for call in w.model.calls)
    assert "a shell command" in other["propose_action"] and "spawned work" in other["resolve_intention"]
    assert "a shell command" not in team["propose_action"] and "a schedule" not in team["propose_action"]
    assert "gave out work" in team["resolve_intention"] and "spawned work" not in team["resolve_intention"]
