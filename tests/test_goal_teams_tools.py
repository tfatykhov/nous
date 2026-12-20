"""What a team can use of the tools the owner allowed to its goal: a member the tools of one connected service, the
coordinator the two sends. What Nous's own rules say of a task is no part of what is checked, and a member that goes
online is shown neither them nor any text of the goal."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from f099_support import (  # noqa: F401
    SEND_EMAIL_ARGS,
    ScriptedModel,
    env_factory,
    register_send_email,
    runner_env,
    use,
)
from goals_support import first_result, reset_goal_report_channel  # noqa: F401
from test_goal_teams_assign import (
    CLEAN,
    FOUND,
    OUT,
    PRIVATE,
    Client,
    assign,
    checks,
    finish,
    refused,
    rows,
    runs,
    set_goal,
    tools,
    world,
)
from test_goal_teams_carrier import DROP
from test_goal_tool_grants_boot import GRANTS
from test_worker_options_recall import RECALLED, stored  # noqa: F401

from nous import team_task, worker_options
from nous.api import tool_classes, tool_policy
from nous.api.execution_context import ExecutionContext
from nous.api.goal_routes import tool_words
from nous.api.runner import AgentRunner
from nous.api.tool_classes import TOOL_CLASSES, McpIdentity
from nous.api.tool_policy import team_use
from nous.api.tools import ToolDispatcher
from nous.autonomy import team as team_tab
from nous.autonomy import tool_guard
from nous.autonomy.tool_guard import ToolGuard
from nous.cognitive.context import MEMORY_FREE_SECTIONS
from nous.config import Settings
from nous.goals import charter
from nous.goals.chain import GoalChain
from nous.goals.grants import GRANT_FACTS, GoalToolGrants, connected_tokens, identity_token
from nous.goals.team_tools import TEAM_TOOLS
from nous.goals.team_view import _task, _tool_label
from nous.goals.team_work import task_loader, task_text, tasks_of
from nous.handlers.subtask_executor import execute_hardened
from nous.heart.schemas import CensorInput
from nous.judge.brief_judge import text_hash

ROOT = Path(__file__).resolve().parents[1]
MAKE, EDIT, FIND = "mcp__pics__make", "mcp__pics__edit", "mcp__shop__find"
PICS, SHOP = uuid.uuid4(), uuid.uuid4()
IDENTITIES = {
    MAKE: McpIdentity(PICS, "a" * 64, "make", server_name="pics", server_host="pics.example.com"),
    EDIT: McpIdentity(PICS, "a" * 64, "edit", server_name="pics", server_host="pics.example.com"),
    FIND: McpIdentity(SHOP, "b" * 64, "find", server_name="shop", server_host="shop.example.com"),
}
OTHER = McpIdentity(uuid.uuid4(), "c" * 64, "make", server_name="pics", server_host="pics.example.com")
REPORT = use("submit_final_report", summary="Kettle A costs 12 units, Kettle B 14 units. " * 2, confidence=0.8)
MAKES = {**OUT, "member": "Maker 1", "title": "Draw the cover", "brief": "Draw a red kettle.", "tools": [MAKE]}
postgres = pytest.mark.postgres_only


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    """Two connected services, both available to background work."""
    monkeypatch.setattr(tool_classes, "_MCP_TOOLS", dict.fromkeys(IDENTITIES, True))
    monkeypatch.setattr(tool_classes, "_MCP_IDENTITIES", dict(IDENTITIES))
    before = tool_guard.current()
    tool_guard.install(ToolGuard())
    yield
    tool_guard.install(before)


async def allowed(runner_env, tmp_path, *names, **over):  # noqa: F811
    """The world of an assignment whose goal was allowed ``names``."""
    w = await world(runner_env, tmp_path, *over.pop("steps", ()), **{**GRANTS, **over})
    for name in names:
        await allow(w, name)
    return w


async def allow(w, name, identity=None):
    given = identity or IDENTITIES.get(name)
    await w.store.grant_tool(w.goal.id, name, given, actor="owner", proof="owner")


async def another_goal(w):
    """Another goal, which was allowed ``MAKE``."""
    other = await w.store.create(
        title="Another", objective="o", done_when="d", proposed_by="owner", origin_channel=w.goal.origin_channel
    )
    await w.store.grant_tool(other.id, MAKE, IDENTITIES[MAKE], actor="owner", proof="owner")


async def revoke(w, name):
    await w.store.revoke_tool(w.goal.id, name, actor="owner", proof="owner")


@postgres
async def test_owner_opt_in_assigns_one_relay_to_a_checked_live_sandbox_member(runner_env, tmp_path, monkeypatch):  # noqa: F811
    from test_box_tools import BOX, boxed, set_run

    w = await boxed(runner_env, tmp_path)
    descriptor = SimpleNamespace(
        name="media", revision="v1", relay_key_env="MEDIA_TOKEN", relay_base_env="MEDIA_URL",
        relay_paths=["/v1/media", "/v1/voice", "/v1/voices/model:generate", "/v1/clip", "/v1/other"],
        relay_allow_get=True,
    )
    enabled = [descriptor]
    monkeypatch.setattr(team_task, "_relay_credentials", AsyncMock(side_effect=lambda: list(enabled)))
    monkeypatch.setattr(team_task, "_task_loader", task_loader(w.db, w.agent))
    try:
        status, error = await tools(w).team_status()
        assert not error and "media" in status and "MEDIA_TOKEN" not in status
        for args in ({**BOX, "relay": "unknown"}, {**PRIVATE, "relay": "media"}):
            assert (await assign(w, args))[1]
        assert not await rows(w)
        answer, error = await assign(w, BOX, relay="media")
        assert not error, answer
        [row] = await rows(w)
        assert row.side == "out" and row.relay == {"name": "media", "revision": "v1"}
        stamp = team_task.TeamTask(row.id, w.root.id, row.n, row.token_cap)
        await set_run(w, row.run_id)
        assert await team_task.assigned_relay(stamp, row.run_id, w.goal.id) == team_task.RelayBinding("media", "v1")
        [run] = await runs(w)
        monkeypatch.setattr(team_task, "_box_start", AsyncMock(return_value=""))
        prompt = await team_task.run_block(w.env.settings, run, stamp)
        assert "GET is allowed on any path" in prompt
        for field in ("MEDIA_TOKEN", "MEDIA_URL", *descriptor.relay_paths[:4], "1 additional approved paths omitted"):
            assert field in prompt
        assert "/v1/other" not in prompt
        for other_stamp, run_id, goal_id in (
            (dataclasses.replace(stamp, task_id=uuid.uuid4()), row.run_id, w.goal.id),
            (dataclasses.replace(stamp, root_id=uuid.uuid4()), row.run_id, w.goal.id),
            (dataclasses.replace(stamp, n=stamp.n + 1), row.run_id, w.goal.id),
            (dataclasses.replace(stamp, cap=stamp.cap + 1), row.run_id, w.goal.id),
            (stamp, uuid.uuid4(), w.goal.id),
            (stamp, row.run_id, uuid.uuid4()),
        ):
            with pytest.raises(team_task.TeamTaskError):
                await team_task.assigned_relay(other_stamp, run_id, goal_id)
        descriptor.revision = "v2"
        with pytest.raises(team_task.TeamTaskError):
            await team_task.assigned_relay(stamp, row.run_id, w.goal.id)
        enabled.clear()
        with pytest.raises(team_task.TeamTaskError):
            await team_task.assigned_relay(stamp, row.run_id, w.goal.id)
        descriptor.revision = "v1"
        enabled.append(descriptor)
        async with w.db.session() as s:
            stored_task = await s.get(type(row), row.id)
            stored_task.relay = None
            await s.commit()
        with pytest.raises(team_task.TeamTaskError):  # deleting the binding must also invalidate its checked digest
            await team_task.assigned_relay(stamp, row.run_id, w.goal.id)
        async with w.db.session() as s:
            stored_task = await s.get(type(row), row.id)
            stored_task.relay = row.relay
            await s.commit()
        await set_run(w, row.run_id, status="pending")
        with pytest.raises(team_task.TeamTaskError):
            await team_task.assigned_relay(stamp, row.run_id, w.goal.id)
    finally:
        team_task.set_box_start(None)


@postgres
async def test_a_checked_live_member_without_a_relay_gets_none(runner_env, tmp_path, monkeypatch):  # noqa: F811
    from test_box_tools import boxed, given

    w = await boxed(runner_env, tmp_path)
    monkeypatch.setattr(team_task, "_task_loader", task_loader(w.db, w.agent))
    try:
        row, stamp = await given(w)
        assert row.relay is None
        assert await team_task.assigned_relay(stamp, row.run_id, w.goal.id) is None
    finally:
        team_task.set_box_start(None)


# ---- giving a connected service's tool to a member -----------------------------------------------------------------


@postgres
async def test_a_member_is_given_the_tools_of_one_service_and_is_a_member_that_goes_online(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE, EDIT)
    client = Client(CLEAN)
    given = [EDIT, "write_file", MAKE, "cache_retrieve", MAKE]
    text, is_error = await assign(w, MAKES, on=tools(w, client=client), tools=given)
    assert not is_error, text
    [task], [run] = await rows(w), await runs(w)
    assert (task.side, task.tools) == ("out", ["cache_retrieve", EDIT, MAKE, "read_skill", "write_file"])
    assert len(client.payloads) == 1 and [c.result for c in await checks(w)] == ["clean"]
    context = ExecutionContext.for_subtask(run, "subtask-1")
    assert context.worker_tools == {*given, "read_skill"} and worker_options.sends_out(context.worker_tools)
    fields = {
        "goal_title": w.goal.title,
        "goal_done_when": w.goal.done_when,
        "member": task.member,
        "title": task.title,
        "brief": task.brief,
        "done_when": task.done_when,
        "role_id": None,
        "role_version": None,
        "model": task.model,
        "input_digests": [],
    }
    bound = [
        "cache_retrieve",
        f"{EDIT}#{identity_token(IDENTITIES[EDIT])}",
        f"{MAKE}#{identity_token(IDENTITIES[MAKE])}",
        "read_skill",
        "write_file",
    ]
    assert task.text_hash == text_hash(tools=bound, **fields)


@postgres
async def test_a_list_without_one_is_hashed_by_its_names(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE)
    assert not (await assign(w, PRIVATE))[1]
    [task] = await rows(w)
    record = await task_loader(w.db, w.agent)(task.id)
    assert record.bound is None
    plain = {f.name: getattr(record, f.name) for f in dataclasses.fields(record)}
    names = ("goal_title", "goal_done_when", "brief", "title", "done_when", "member", "role_id", "role_version")
    digest = text_hash(tools=task.tools, model=task.model, input_digests=(), **{name: plain[name] for name in names})
    assert task.text_hash == digest


@postgres
async def test_the_status_and_a_refusal_name_the_connected_tools_that_can_be_given_now(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path)
    plain = (await tools(w).team_status())[0]
    assert "connected" not in plain and "connected" not in await refused(
        w, "The tools of members", tools=["list_tasks"]
    )
    await allow(w, MAKE)
    await allow(w, FIND)
    tool_classes._MCP_TOOLS[FIND] = False
    words = f"Of this goal's connected services a member can be given, with cache_retrieve and write_file only: {MAKE}."
    assert (await tools(w).team_status())[0] == f"{plain}\n{words}"
    said = {"cannot be given to a member": "list_tasks", "by this name": "mcp__pics__none", "cannot be used now": FIND}
    for why, name in said.items():
        assert words in await refused(w, why, tools=[name])


@postgres
async def test_the_allowance_of_another_agents_goal_is_not_read(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE)
    async with w.db.session() as s:
        assert await connected_tokens(s, w.agent, w.goal.id, [MAKE]) == {MAKE: identity_token(IDENTITIES[MAKE])}
        assert await connected_tokens(s, "another-agent", w.goal.id, [MAKE]) == {}
        assert await connected_tokens(s, w.agent, w.goal.id, ["web_search"]) is None


async def _never_allowed(w):
    await revoke(w, MAKE)


async def _another_server(_w):
    tool_classes._MCP_IDENTITIES[MAKE] = OTHER


async def _server_off(_w):
    tool_classes._MCP_TOOLS[MAKE] = False


async def _not_connected(_w):
    tool_classes.forget_mcp_tool(MAKE)


async def _held(_w):
    tool_guard.install(ToolGuard(denied=frozenset({MAKE})))


async def _allowances_off(w):
    object.__setattr__(w.env.settings, "goal_tool_grants_enabled", False)


@postgres
@pytest.mark.parametrize(
    ("change", "words"),
    [
        (_never_allowed, "only when the owner allowed it to this goal"),
        (_allowances_off, "only when the owner allowed it to this goal"),
        (_another_server, "cannot be used now"),
        (_server_off, "cannot be used now"),
        (_not_connected, "cannot be used now"),
        (_held, "cannot be used now"),
    ],
)
async def test_a_tool_the_goal_does_not_have_as_the_owner_allowed_it_is_not_given(runner_env, tmp_path, change, words):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE)
    await change(w)
    client = Client(CLEAN)
    await refused(w, words, MAKES, on=tools(w, client=client))
    assert client.payloads == []


@postgres
async def test_another_goals_allowance_is_not_this_ones(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path)
    await another_goal(w)
    await refused(w, "only when the owner allowed it to this goal", MAKES)


BESIDE = sorted(TEAM_TOOLS - {"cache_retrieve", "write_file", "read_skill"})  # read_skill: every member's


@postgres
@pytest.mark.parametrize("beside", BESIDE)
async def test_nothing_but_its_folder_and_a_long_result_stands_beside_one(runner_env, tmp_path, beside):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE, "browser_task")
    text = await refused(w, "and nothing else", MAKES, tools=[MAKE, beside])
    assert beside in text and "to another member" in text
    await refused(w, "cannot be listed", MAKES, tools=[MAKE, "send_email"])


@postgres
@pytest.mark.parametrize("name", ["research", "writing"])
async def test_a_set_that_holds_another_tool_does_not_stand_beside_one_either(runner_env, tmp_path, name):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE)
    await refused(w, "and nothing else", MAKES, tools=[MAKE, f"set:{name}"])


@postgres
async def test_two_services_are_two_members(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE, FIND)
    await refused(w, "one connected service", MAKES, tools=[MAKE, FIND])
    assert not (await assign(w, MAKES))[1]
    assert not (await assign(w, MAKES, on=tools(w, arrival_n=2), member="Finder 1", tools=[FIND]))[1]


@postgres
async def test_the_service_is_the_allowances_and_not_the_names(runner_env, tmp_path):  # noqa: F811
    tool_classes._MCP_IDENTITIES[EDIT] = dataclasses.replace(IDENTITIES[EDIT], server_id=SHOP)
    w = await allowed(runner_env, tmp_path, MAKE)
    await allow(w, EDIT, tool_classes._MCP_IDENTITIES[EDIT])
    await refused(w, "one connected service", MAKES, tools=[MAKE, EDIT])


@postgres
async def test_the_member_of_a_private_task_is_not_given_one(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE)
    assert not (await assign(w, PRIVATE))[1]
    [run] = await runs(w)
    # A legacy private run has no durable record of which tools it called.
    await finish(w, run, metadata_={k: v for k, v in run.metadata_.items() if k != "team_private_read"})
    await refused(w, "has worked on the private side", MAKES, on=tools(w, arrival_n=2), member=PRIVATE["member"])


def test_no_other_list_may_name_one():
    assert not any(name.startswith("mcp__") for name in TEAM_TOOLS)
    settings = Settings(_env_file=None, ANTHROPIC_API_KEY="k")
    for names in ([MAKE], [MAKE, "write_file"]):
        with pytest.raises(worker_options.WorkerOptionsError, match="cannot be listed"):
            worker_options.resolve_tools(names, settings.worker_tool_sets)
        assert "cannot be listed" in worker_options.sets_problem({"pics": names})


# ---- the run -------------------------------------------------------------------------------------------------------


async def run_it(w):
    team_task.set_task_loader(task_loader(w.db, w.agent))
    try:
        return await execute_hardened(
            (await runs(w))[0], "subtask-1", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings
        )
    finally:
        team_task.set_task_loader(None)


@postgres
async def test_its_run_starts_while_the_allowance_is_as_it_was(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE, steps=([REPORT],))
    assert not (await assign(w, MAKES))[1]
    _text, result = await run_it(w)
    assert result.ok and len(w.model.calls) == 1


async def _allowed_again_elsewhere(w):
    await revoke(w, MAKE)
    tool_classes._MCP_IDENTITIES[MAKE] = OTHER
    await allow(w, MAKE, OTHER)


async def _no_longer_allowed(w):
    await revoke(w, MAKE)


async def _allowed_to_another_goal_only(w):
    await revoke(w, MAKE)
    await another_goal(w)


@postgres
@pytest.mark.parametrize("change", [_allowed_again_elsewhere, _no_longer_allowed, _allowed_to_another_goal_only])
async def test_a_run_whose_allowance_changed_before_it_started_makes_no_call(runner_env, tmp_path, change):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE)
    assert not (await assign(w, MAKES))[1]
    await change(w)
    _text, result = await run_it(w)
    assert not result.ok and w.model.calls == []
    assert "no longer allowed to the goal as it was" in (await runs(w))[0].error


@postgres
async def test_in_its_run_the_allowance_is_asked_at_each_call_and_nothing_else_is_lifted(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE, EDIT, FIND, "send_email")
    runner = AgentRunner(SimpleNamespace(), None, SimpleNamespace(), w.env.settings)
    dispatcher = ToolDispatcher()

    async def handler(**_kw):
        raise AssertionError("a tool ran")

    for name in sorted({*TOOL_CLASSES, *IDENTITIES} - tool_policy.INTERNAL_ONLY_EXTRA_TOOLS - {"submit_final_report"}):
        dispatcher.register(name, handler, {"type": "object", "properties": {}, "description": name})
    runner.set_dispatcher(dispatcher)
    view = GoalToolGrants(w.db, w.env.settings)
    runner.set_goal_lift(view.lifts, view.note_used)
    assert await view.refresh()
    assert not (await assign(w, MAKES, tools=[MAKE, "write_file"]))[1]
    context = ExecutionContext.for_subtask((await runs(w))[0], "subtask-1")
    offered = runner._offered_tools(context, "task", is_subtask=True, tool_filter=None, refuse_active=False)
    names = frozenset(tool["name"] for tool in offered)
    assert names == {MAKE, "read_skill", "write_file"}  # what the goal was allowed besides it is not the member's

    def call(name):
        return runner._authorize_lifted(context, name, names, "subtask-1", {})[0]

    assert call(MAKE) is None
    for name in (EDIT, FIND, "send_email", "web_search", "read_file", "recall_deep"):
        assert call(name).code == "worker_tools"
    tool_classes._MCP_TOOLS[MAKE] = False  # the owner turns the service off for background work
    assert call(MAKE) is not None
    tool_classes._MCP_TOOLS[MAKE] = True
    assert runner._lift_at_dispatch(context, MAKE, {}, lifted=True, commands=False)[0] is None
    await revoke(w, MAKE)
    assert await view.refresh_goal(w.goal.id)
    assert call(MAKE) is not None
    assert "no longer allowed" in runner._lift_at_dispatch(context, MAKE, {}, lifted=True, commands=False)[0]


@postgres
@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative artifact reads require POSIX")
async def test_owner_approval_keeps_the_checked_binary_digest(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE)
    text, failed = await assign(w, OUT)
    assert not failed, text
    [producer] = await rows(w)
    await finish(w, (await runs(w))[0])
    path = f"intentions/{producer.root_id}/tasks/{producer.n}/out/archive.bin"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_bytes(b"first")
    turn = tools(w, arrival_n=2, client=Client(FOUND))
    args = {**MAKES, "brief": OUT["brief"], "artifacts": [path]}
    assert "was not started" in (await assign(w, args, on=turn))[0]
    await assign(w, args, on=turn, task=2, justify="The size is needed.")
    consumer = (await rows(w))[-1]
    assert consumer.not_started == "found_twice"
    approval = {"task": consumer.n, "text_hash": consumer.text_hash}
    target.write_bytes(b"other")
    text, started = await tools(w, arrival_n=3).start_asked(approval)
    assert not started and "changed since it was checked" in text
    target.write_bytes(b"first")
    text, started = await tools(w, arrival_n=3).start_asked(approval)
    assert started, text


async def view_bound(w) -> GoalToolGrants:
    view = GoalToolGrants(w.db, w.env.settings)
    w.env.runner.set_goal_lift(view.lifts, view.note_used)
    assert await view.refresh()
    return view


@postgres
@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative artifact reads require POSIX")
@pytest.mark.parametrize(
    "change", ["none", "named_operation", "changed", "revoked", "cancel_during_read", "pause_during_read"]
)
async def test_a_service_receives_only_the_sibling_bytes_bound_at_assignment(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    change,
):
    from mcp.types import CallToolResult
    from test_box_tools import _context, boxed, call, given, ran, set_run
    from test_mcp_client_manager import _manager, _tool

    from nous.mcp_client.config import FileOperation, ServerConfig

    named = change == "named_operation"
    member_tool = "mcp__-f__pics__verify" if named else MAKE

    async def upload(_kwargs):
        if change == "changed":
            target.write_bytes(b"replacement")
        if change == "revoked":
            await revoke(w, MAKE)
            await grants.refresh_goal(w.goal.id)
        return [use(member_tool, file=f"nous-artifact:{path}")]

    w = await boxed(runner_env, tmp_path, upload, [REPORT], **GRANTS)
    config = ServerConfig(
        id=PICS, name="pics", url="https://pics.example.com/api", background=True, team_artifact_max_bytes=4096,
        file_operations=[FileOperation(name="verify", tool="make", arguments={"file": "{{file_base64}}"})]
        if named else [],
    )
    schema = {"type": "object", "properties": {"file": {"type": "string"}}, "required": ["file"]}
    raw = _tool("pics", "make", permission="deny" if named else "allow", schema=schema)
    manager, _, server = await _manager([(config, [raw])], dispatcher=w.env.dispatcher)
    try:
        await allow(w, member_tool, tool_classes.mcp_tool_identity(member_tool))
        grants = await view_bound(w)
        producer, stamp = await given(w)
        content = b"\x00\xff\x01artifact payload"
        if named:
            receipt = {"sha256": hashlib.sha256(content).hexdigest()}
            server.result = CallToolResult(content=[], structuredContent=receipt)
        w.box.answers = [ran(), ran(), ran(), content, b""]  # its start, the keep, its empty list
        await w.tools.start(stamp, [])  # a keep goes into the try its run's start made, in this task
        ctx = dataclasses.replace(_context(w, stamp), subtask_id=producer.run_id)
        text, failed, _ = await call(w.tools, "box_keep", ctx=ctx, path="build.bin")
        assert not failed, text
        path = f"intentions/{producer.root_id}/tasks/{producer.n}/out/kept-1-build.bin"
        assert path in text
        await w.tools.finish(stamp, producer.run_id)
        await finish(w, (await runs(w))[0])
        target = tmp_path / path
        assert path in (await tools(w).team_status(artifact_session=w.row.n))[0]
        judge = Client(CLEAN)
        text, failed = await assign(
            w, MAKES, on=tools(w, arrival_n=2, client=judge), artifacts=[path], tools=[member_tool]
        )
        assert not failed, text
        assert "build.bin" in judge.texts and "artifact payload" not in judge.texts
        consumer = (await runs(w))[-1]
        await set_run(w, consumer.id)
        stopped = False
        if change in ("pause_during_read", "cancel_during_read"):
            read = team_task._artifact_bytes
            loop = asyncio.get_running_loop()

            def stop_after_read(*args):
                nonlocal stopped
                data = read(*args)
                stop = (
                    set_goal(w, state="paused", pause_reason="owner")
                    if change == "pause_during_read"
                    else set_run(w, consumer.id, status="cancelled")
                )
                asyncio.run_coroutine_threadsafe(stop, loop).result(timeout=8)
                stopped = True
                return data

            monkeypatch.setattr(team_task, "_artifact_bytes", stop_after_read)
        team_task.set_task_loader(task_loader(w.db, w.agent))
        _text, result = await execute_hardened(
            consumer, "subtask-service", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings
        )
        assert result.ok == (change != "cancel_during_read"), result
        if change in ("none", "named_operation"):
            assert server.calls, w.model.calls[-1]["messages"][-1]["content"][0]["content"]
            [(name, arguments)] = server.calls
            assert name == "make"
            received = base64.b64decode(arguments["file"], validate=True)
            assert hashlib.sha256(received).digest() == hashlib.sha256(content).digest()
            if named:
                assert hashlib.sha256(content).hexdigest() in str(w.model.calls[-1]["messages"])
        else:
            assert server.calls == []
            if change in ("pause_during_read", "cancel_during_read"):
                assert stopped
                if change == "pause_during_read":
                    assert "changed during the read" in str(w.model.calls[-1]["messages"])
        assert base64.b64encode(content).decode() not in str(w.model.calls)
    finally:
        team_task.set_task_loader(None)
        team_task.set_box_start(None)
        await manager.close()


@postgres
@pytest.mark.parametrize("foreign_goal", [True, False])
async def test_a_service_refuses_an_output_of_another_goal_or_a_private_task(runner_env, tmp_path, foreign_goal):  # noqa: F811
    from sqlalchemy import update

    from nous.storage.models import TeamTask

    w = await allowed(runner_env, tmp_path, MAKE)
    assert not (await assign(w, OUT if foreign_goal else PRIVATE))[1]
    [producer] = await rows(w)
    if foreign_goal:
        other = await w.store.create(
            title="Other", objective="o", done_when="d", proposed_by="owner", origin_channel=w.goal.origin_channel
        )
        async with w.db.session() as s:
            await s.execute(update(TeamTask).where(TeamTask.id == producer.id).values(goal_id=other.id, cycle_n=None))
            await s.commit()
    path = f"intentions/{producer.root_id}/tasks/{producer.n}/out/build.bin"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_bytes(b"unavailable")
    assert path not in (await tools(w).team_status(artifact_session=w.row.n))[0]
    await refused(
        w,
        "online task of this goal",
        MAKES,
        on=tools(w, arrival_n=2),
        artifacts=[path],
    )


def plain_artifact_reads(monkeypatch):
    """The file's bytes without the confined read, which needs POSIX: what is bound and checked around it runs as is."""

    def read(path, workspace_dir, limit):
        team_task.artifact_owner(path)
        try:
            data = (Path(workspace_dir) / path).read_bytes()
        except OSError:
            raise team_task.PathRefused("it is missing, or cannot be read") from None
        if len(data) > limit:
            raise team_task.PathRefused("the artifact exceeds the size limit")
        return data

    monkeypatch.setattr(team_task, "_artifact_bytes", read)


async def deploy_world(runner_env, tmp_path, monkeypatch, names):  # noqa: F811
    """Task 1 builds online; task 2, a member of a connected service, waits for it to send ``names`` of its out/."""
    plain_artifact_reads(monkeypatch)
    w = await allowed(runner_env, tmp_path, MAKE)
    assert not (await assign(w, OUT))[1]
    [build] = await rows(w)
    w.paths = [f"intentions/{build.root_id}/tasks/{build.n}/out/{name}" for name in names]
    return w


@postgres
async def test_a_deploy_task_names_files_its_build_has_not_written_and_binds_them_as_it_starts(  # noqa: F811
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    w = await deploy_world(runner_env, tmp_path, monkeypatch, [f"f{i}.js" for i in range(team_task.ARTIFACTS_MAX)])
    later = tools(w, arrival_n=2)
    await refused(w, f"at most {team_task.ARTIFACTS_MAX} distinct", MAKES, on=later, after=[1],
                  artifacts=[*w.paths, w.paths[0].replace("f0", "f99")])
    stray = w.paths[0].replace("/tasks/1/", "/tasks/9/")
    await refused(w, "online task of this goal", MAKES, on=later, after=[1], artifacts=[stray])
    text, failed = await assign(w, MAKES, on=later, after=[1], artifacts=w.paths)
    assert not failed and "waits for task 1" in text, text
    deploy = (await rows(w))[1]
    assert [item for item in deploy.inputs if item.get("kind") == "artifact"] == [
        {"kind": "artifact", "path": path} for path in w.paths
    ]
    status, failed = await later.team_status()
    assert not failed and "waiting for task 1" in status, status
    for i, path in enumerate(w.paths):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(f"file {i}".encode())
    await finish(w, (await runs(w))[0])
    said = await tools(w, arrival_n=3).start_ready()
    assert "Task 2 (Maker 1) was started" in said, said
    deploy = (await rows(w))[1]
    bound = [item for item in deploy.inputs if item.get("kind") == "artifact"]
    assert [(item["path"], item["digest"]) for item in bound] == [
        (path, hashlib.sha256(f"file {i}".encode()).hexdigest()) for i, path in enumerate(w.paths)
    ]
    # The run's record is bound to those bytes, and a run of 32 files passes the check of a run.
    record = await task_loader(w.db, w.agent, w.env.settings)(deploy.id)
    assert len(record.artifacts) == team_task.ARTIFACTS_MAX
    assert team_task._hash_of(record, record.input_digests) == record.text_hash == deploy.text_hash
    run = next(r for r in await runs(w) if r.id == deploy.run_id)
    stamp = team_task.TeamTask(deploy.id, deploy.root_id, deploy.n, deploy.token_cap)
    assert team_task._changed(run, stamp, record) == []


@postgres
async def test_a_deploy_task_whose_file_was_not_written_is_not_started_and_says_which(  # noqa: F811
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    w = await deploy_world(runner_env, tmp_path, monkeypatch, ["index.html", "app.js"])
    text, failed = await assign(w, MAKES, on=tools(w, arrival_n=2), after=[1], artifacts=w.paths)
    assert not failed, text
    (tmp_path / w.paths[0]).parent.mkdir(parents=True)
    (tmp_path / w.paths[0]).write_bytes(b"<html></html>")
    await finish(w, (await runs(w))[0])
    said = await tools(w, arrival_n=3).start_ready()
    assert "Task 2 (Maker 1) will not be started: a file it is to send could not be read" in said, said
    assert f"{w.paths[1]}: it is missing" in said
    deploy = (await rows(w))[1]
    assert deploy.not_started == "blocked" and deploy.run_id is None
    assert len(await runs(w)) == 1


def write_out(tmp_path, folder, names):
    for name in names:
        (tmp_path / folder / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / folder / name).write_bytes(name.encode())


async def started_deploy(w, tmp_path):
    """Task 1 done, and task 2 started by itself; its row and the block of its run's prompt."""
    await finish(w, (await runs(w))[0])
    said = await tools(w, arrival_n=3).start_ready()
    assert "Task 2 (Maker 1) was started" in said, said
    deploy = (await rows(w))[1]
    run = next(r for r in await runs(w) if r.id == deploy.run_id)
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        stamp = team_task.TeamTask(deploy.id, deploy.root_id, deploy.n, deploy.token_cap)
        block = await team_task.run_block(w.env.settings, run, stamp)
    finally:
        team_task.set_task_loader(None)
    return deploy, block


@postgres
async def test_a_deploy_task_given_its_builds_folder_sends_every_file_written_there_by_the_start(  # noqa: F811
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    w = await deploy_world(runner_env, tmp_path, monkeypatch, [])
    folder = f"intentions/{(await rows(w))[0].root_id}/tasks/1/out/"
    text, failed = await assign(w, MAKES, on=tools(w, arrival_n=2), after=[1], artifacts=[folder])
    assert not failed and "waits for task 1" in text, text
    write_out(tmp_path, folder, ["kept-2-app.js", "kept-1-index.html", "css/site.css", ".hidden", ".git/config"])
    deploy, block = await started_deploy(w, tmp_path)
    expanded = [f"{folder}{name}" for name in ("css/site.css", "kept-1-index.html", "kept-2-app.js")]
    assert [(i["path"], i["size"]) for i in deploy.inputs if i.get("kind") == "artifact"] == [
        (path, len(path.rpartition("/out/")[2])) for path in expanded
    ]
    # The member is shown each file's reference exactly as it writes it.
    listed = block.partition("Assigned binary outputs")[2]
    assert listed.splitlines()[1:] == [json.dumps(f"nous-artifact:{path}") for path in expanded], block


@postgres
async def test_a_folder_of_more_files_than_a_member_may_send_is_refused(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await deploy_world(runner_env, tmp_path, monkeypatch, [])
    folder = f"intentions/{(await rows(w))[0].root_id}/tasks/1/out/"
    write_out(tmp_path, folder, [f"f{i}.js" for i in range(team_task.ARTIFACTS_MAX + 1)])
    await finish(w, (await runs(w))[0])
    await refused(w, f"33 files, more than {team_task.ARTIFACTS_MAX}", MAKES, on=tools(w, arrival_n=2),
                  artifacts=[folder])


@postgres
async def test_the_folder_of_a_task_still_at_work_goes_only_to_a_task_that_waits_for_it(  # noqa: F811
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    w = await deploy_world(runner_env, tmp_path, monkeypatch, ["index.html"])
    folder = f"intentions/{(await rows(w))[0].root_id}/tasks/1/out/"
    write_out(tmp_path, folder, ["index.html"])
    later = tools(w, arrival_n=2)
    await refused(w, "task 1 is still working: give its whole out/ folder to a task that waits for it", MAKES,
                  on=later, artifacts=[folder])
    assert not (await assign(w, MAKES, on=later, artifacts=w.paths))[1]  # a file of it, named, as before


GITHUB_TOKEN_NAME = "ghp_" + "a1B2" * 9 + ".txt"


@postgres
@pytest.mark.parametrize("waits", [False, True])
async def test_a_folder_file_whose_name_looks_like_a_key_is_not_sent(runner_env, tmp_path, monkeypatch, waits):  # noqa: F811
    w = await deploy_world(runner_env, tmp_path, monkeypatch, [])
    folder = f"intentions/{(await rows(w))[0].root_id}/tasks/1/out/"
    write_out(tmp_path, folder, ["index.html", GITHUB_TOKEN_NAME])
    await finish(w, (await runs(w))[0])
    words = "holds what looks like a password or a key; a task is never given one"
    if not waits:
        await refused(w, words, MAKES, on=tools(w, arrival_n=2), artifacts=[folder])
        return
    # It waits on another task, so the folder is read only as it starts, and nothing of task 1 is handed on to it.
    turn = tools(w, arrival_n=2)
    assert not (await assign(w, OUT, member="Dee", on=turn))[1]
    text, failed = await assign(w, MAKES, on=turn, after=[2], artifacts=[folder])
    assert not failed and "waits for task 2" in text, text
    await finish(w, (await runs(w))[-1])
    said = await tools(w, arrival_n=3).start_ready()
    assert "Task 3 (Maker 1) will not be started" in said and words in said, said
    assert (await rows(w))[2].not_started == "blocked"


@postgres
async def test_a_deploy_task_whose_builds_folder_is_empty_at_its_start_is_not_started(  # noqa: F811
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    w = await deploy_world(runner_env, tmp_path, monkeypatch, [])
    folder = f"intentions/{(await rows(w))[0].root_id}/tasks/1/out/"
    assert not (await assign(w, MAKES, on=tools(w, arrival_n=2), after=[1], artifacts=[folder]))[1]
    await finish(w, (await runs(w))[0])
    said = await tools(w, arrival_n=3).start_ready()
    assert f"will not be started: a file it is to send could not be read as it started: {folder}: the folder has " \
        "no files" in said, said
    assert (await rows(w))[1].not_started == "blocked"


@postgres
async def test_a_waiting_task_whose_files_were_read_when_it_was_given_out_starts_with_them(  # noqa: F811
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """A row given out before files were left to the start: its files read and hashed then, its hash bound to them."""
    from nous.goals.team_tools import TeamTools

    w = await deploy_world(runner_env, tmp_path, monkeypatch, ["index.html"])
    write_out(tmp_path, w.paths[0].rpartition("/")[0], ["index.html"])
    now = TeamTools._bind_artifacts
    monkeypatch.setattr(TeamTools, "_bind_artifacts", lambda self, asked, _after: now(self, asked, None))
    assert not (await assign(w, MAKES, on=tools(w, arrival_n=2), after=[1], artifacts=w.paths))[1]
    monkeypatch.setattr(TeamTools, "_bind_artifacts", now)
    old = (await rows(w))[1]
    digest = hashlib.sha256(b"index.html").hexdigest()
    assert old.not_started == "waiting" and old.inputs[-1] == {
        "kind": "artifact", "path": w.paths[0], "digest": digest, "size": 10
    }
    deploy, block = await started_deploy(w, tmp_path)
    artifacts = [item for item in deploy.inputs if item.get("kind") == "artifact"]
    assert artifacts == [old.inputs[-1]] and deploy.text_hash == old.text_hash
    assert json.dumps(f"nous-artifact:{w.paths[0]}") in block


@postgres
async def test_a_members_run_makes_its_call_and_after_a_revoke_makes_none(runner_env, tmp_path):  # noqa: F811
    async def revoked(_kwargs):
        await revoke(w, MAKE)
        assert await view.refresh_goal(w.goal.id)
        return [use(MAKE, what="second")]

    w = await allowed(runner_env, tmp_path, MAKE, steps=([use(MAKE, what="first")], revoked, [REPORT]))
    made = []

    async def make(**kwargs):
        made.append(kwargs.get("what"))
        return {"content": [{"type": "text", "text": "a red kettle"}]}

    schema = {"type": "object", "properties": {"what": {"type": "string"}}, "description": "Make a picture."}
    w.env.dispatcher.register(MAKE, make, schema)
    view = await view_bound(w)
    assert not (await assign(w, MAKES))[1]
    _text, result = await run_it(w)
    assert result.ok and made == ["first"]
    assert "a red kettle" in str(w.model.calls[1]["messages"])
    assert "is not allowed in this turn" in str(w.model.calls[2]["messages"][-1])


@postgres
@pytest.mark.parametrize("given", [True, False])
async def test_a_coordinators_turn_sends_what_the_goal_was_allowed_to_send(runner_env, tmp_path, given):  # noqa: F811
    mail = use("send_email", **SEND_EMAIL_ARGS)
    w = await allowed(runner_env, tmp_path, *(["send_email"] if given else []), steps=([mail], [DROP]))
    calls = register_send_email(w.env)
    await view_bound(w)
    await first_result(w, w.root)
    assert await w.cont.run_arrival(w.root.id) is not None
    assert len(calls) == (1 if given else 0)


# ---- what Nous's own rules say of a task ----------------------------------------------------------------------------

GUIDANCE = "Name the source beside each price."
BACKGROUND = "Kettles are sold by capacity."
TASK = "Compare the prices of three kettles."
GOAL_DONE = "Every price has its source beside it, and a note says how the prices were read."


async def steer(w, pattern="prices|charges"):
    await w.env.heart.add_censor(
        CensorInput(trigger_pattern=pattern, reason="r", action="steer", action_instruction=GUIDANCE)
    )


class Judge(Client):
    """Lists, of the words it was told to look for, those that stand in what it was sent."""

    def __init__(self, *words) -> None:
        super().__init__()
        self.words = words
        self.sent: list[dict] = []

    async def call(self, payload, call_context=None):
        message = payload["messages"][0]["content"][0]["text"]
        self.sent.append(json.loads(message))
        listed = [{"quote": word, "kind": "money", "why": "Not needed."} for word in self.words if word in message]
        self.answers = [{"details": listed}]
        return await super().call(payload, call_context)


@postgres
async def test_neither_a_rules_guidance_nor_the_goals_words_stop_a_task(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path)
    await steer(w)
    await set_goal(w, done_when=GOAL_DONE)
    judge = Judge(GUIDANCE, "Active Guidance", "Every price has its source beside it", w.goal.title)
    text, is_error = await assign(w, OUT, on=tools(w, client=judge), brief=TASK)
    assert not is_error and "was given to" in text, text
    [sent] = judge.sent
    assert sent["brief"] == TASK and sent["goal"] == {"title": w.goal.title, "done_when": GOAL_DONE}
    assert GUIDANCE not in json.dumps(sent)
    [task], [run] = await rows(w), await runs(w)
    assert task.brief == TASK and GUIDANCE not in f"{run.task}{run.metadata_}"
    assert [(c.result, c.found) for c in await checks(w)] == [("clean", 0)]


@postgres
async def test_what_the_brief_itself_holds_still_stops_it_and_a_second_round_without_it_starts_it(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path)
    await steer(w)
    turn = tools(w, client=Judge(BACKGROUND, GUIDANCE))
    text, _ = await assign(w, OUT, on=turn, brief=f"{BACKGROUND} {TASK}")
    assert text.startswith("Task 1 was not started") and BACKGROUND in text and GUIDANCE not in text
    assert await runs(w) == []
    text, is_error = await assign(w, OUT, on=turn, brief=TASK, task=1)
    assert not is_error and "was given to" in text, text


@postgres
async def test_a_member_that_does_not_go_online_is_shown_the_guidance_beside_its_brief(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, steps=([REPORT],))
    await steer(w)
    assert not (await assign(w, PRIVATE))[1]
    [task], [run] = await rows(w), await runs(w)
    assert task.brief == PRIVATE["brief"] and GUIDANCE not in run.task
    assert run.metadata_[team_task.GUIDANCE_KEY] == f"## Active Guidance\n- {GUIDANCE}"
    _text, result = await run_it(w)
    assert result.ok and str(w.model.calls[0]).count(GUIDANCE) == 1


@postgres
async def test_a_task_no_rule_speaks_of_has_no_guidance(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path)
    await steer(w, pattern="nothing of the kind")
    assert not (await assign(w, PRIVATE))[1]
    assert team_task.GUIDANCE_KEY not in (await runs(w))[0].metadata_


@postgres
@pytest.mark.parametrize("base", [OUT, PRIVATE, MAKES])
@pytest.mark.parametrize("action", ["refuse", "abort"])
async def test_a_rule_that_refuses_still_refuses(runner_env, tmp_path, base, action):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE)
    await w.env.heart.add_censor(CensorInput(trigger_pattern="kettle", reason="no kettles", action=action))
    client = Client(CLEAN)
    await refused(w, "no kettles", base, on=tools(w, client=client))
    assert client.payloads == []


# ---- what a member's prompt holds ----------------------------------------------------------------------------------


async def prompt_of(env, names, **extra) -> str:
    """Everything a run of a team's task with ``names`` sends the model, through the real prompt."""
    root, task_id = uuid.uuid4(), uuid.uuid4()
    texts = {"member": "Researcher 1", "title": "Read the snow report", "brief": "Compare two", "done_when": "Done"}
    sub = await env.heart.subtasks.create(task=task_text(**texts), model="claude-x", timeout=60)
    stamp = team_task.build_stamp(team_task.TeamTask(task_id, root, 1, 100_000))
    sub.metadata_ = {
        "intention": {"id": str(uuid.uuid4()), "root_id": str(root), "authority": "internal_only"},
        "max_attempts": 1,
        **worker_options.build_stamp(None, names),
        **(stamp if not extra.get("plain") else {}),
    }
    record = team_task.CheckedTask(
        run_id=sub.id,
        root_id=root,
        n=1,
        cap=100_000,
        goal_title="kestrelgoaltitle",
        goal_done_when="kestrelgoaldone",
        tools=tuple(names),
        role_id=None,
        role_version=None,
        model="claude-x",
        input_digests=(),
        text_hash="",
        task_text=sub.task,
        **texts,
    )
    record = dataclasses.replace(record, text_hash=team_task._hash_of(record, ()))
    team_task.set_task_loader(AsyncMock(return_value=record))
    model = ScriptedModel([REPORT])
    runner = AgentRunner(env.cognitive, env.brain, env.heart, env.settings)
    runner._call_api = model
    runner.set_dispatcher(ToolDispatcher())
    try:
        session = f"subtask-{task_id.hex[:8]}"
        _text, result = await execute_hardened(sub, session, runner=runner, heart=env.heart, settings=env.settings)
    finally:
        team_task.set_task_loader(None)
    assert result.ok and len(model.calls) == 1, result.reason
    return str(model.calls[0]).replace("\\n", "\n")


@postgres
@pytest.mark.parametrize("names", [("web_search",), (MAKE,), (MAKE, "write_file")])
async def test_the_prompt_of_a_member_that_goes_online_holds_no_memory_no_rules_and_no_goal(stored, names):  # noqa: F811
    text = await prompt_of(stored, names)
    for word in (*RECALLED, "kestrelrule", "kestrelgoaltitle", "kestrelgoaldone", "Active Censors"):
        assert word not in text, word
    blocks = set(re.findall(r"^## ([A-Z][A-Za-z/ ]+)$", text, re.M))
    kept = (MEMORY_FREE_SECTIONS - {"Active Censors"}) | {"Tool Instructions"}  # the last is fixed text of the runner
    assert blocks and blocks <= kept, blocks - kept


@postgres
async def test_the_prompt_of_another_member_and_of_another_task_that_goes_online_keeps_the_rules(stored):  # noqa: F811
    private = await prompt_of(stored, ("read_file",))
    assert "## Active Censors" in private and "kestrelrule" in private and "kestrelfact" in private
    assert "kestrelgoaltitle" not in private and "kestrelgoaldone" not in private
    plain = await prompt_of(stored, ("web_search",), plain=True)  # no team's
    assert "## Active Censors" in plain and "kestrelrule" in plain and "kestrelfact" not in plain


# ---- what the session is told, and the coordinator ------------------------------------------------------------------


@postgres
async def test_a_coordinator_is_told_what_is_its_own_and_what_is_a_members(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE, "send_email", "browser_task")
    view = GoalToolGrants(w.db, w.env.settings)
    assert await view.refresh()
    chain = GoalChain(w.db, w.env.settings, w.store, tool_grants=view, heart=w.env.heart)
    block = (await chain.turn_context(w.root.id)).block
    assert f"- {MAKE}: a tool of the MCP server pics." in block
    for name in ("send_email", "browser_task"):
        assert f"- {name}: {GRANT_FACTS[name].does}." in block
    assert block.index(f"- {MAKE}") < block.index(charter.TEAM_TOOLS_RULE) < block.index(charter.TOOLS_RULE)
    assert "not available now" not in block
    tool_classes._MCP_TOOLS[MAKE] = False
    assert f"- {MAKE}: not available now." in (await chain.turn_context(w.root.id)).block
    for name in (MAKE, "send_email", "browser_task"):
        await revoke(w, name)
    block = (await chain.turn_context(w.root.id)).block
    assert charter.TEAM_TOOLS_RULE not in block and f"{charter.TOOLS_HEADING} none." in block


def test_the_section_of_a_goal_without_a_team_is_as_before():
    lines = [charter.ToolLine(MAKE, "a tool of the MCP server pics"), charter.ToolLine("send_email", "send email")]
    plain = charter.tools_section(lines)
    assert charter.TEAM_TOOLS_RULE not in plain
    with_team = charter.tools_section(lines, team=True)
    assert with_team == plain.replace(charter.TOOLS_RULE, f"{charter.TEAM_TOOLS_RULE}\n{charter.TOOLS_RULE}")
    assert charter.tools_section([], team=True) == charter.tools_section([])


def test_a_tool_nobody_in_a_team_uses_is_told_as_not_available(monkeypatch):
    assert {team_use(name) for name in (*GRANT_FACTS, MAKE)} == {"a member", "the coordinator"}
    assert team_use("a_new_tool") == "not in a team"


@postgres
async def test_a_tool_nobody_in_a_team_uses_is_not_offered_to_its_session(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await allowed(runner_env, tmp_path, "send_email")
    monkeypatch.setattr(tool_policy, "team_use", lambda _tool: tool_policy.TEAM_NOBODY)
    view = GoalToolGrants(w.db, w.env.settings)
    assert await view.refresh()
    chain = GoalChain(w.db, w.env.settings, w.store, tool_grants=view, heart=w.env.heart)
    assert "- send_email: not available now." in (await chain.turn_context(w.root.id)).block
    w.driver.tool_grants = view
    assert [line.does for line in await w.driver._tool_lines(w.goal)] == [None]


# ---- the screens ---------------------------------------------------------------------------------------------------


def fields(source: str, name: str) -> set[str]:
    body = re.search(rf"export interface {name} \{{(.*?)\}}", source, re.S).group(1)
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
    return set(re.findall(r"(?:^|[;\n{{]|\s)\s*(\w+)\??:", body))


@pytest.mark.parametrize(
    ("tool", "use"),
    [
        (MAKE, "a member"),
        ("browser_task", "a member"),
        ("send_email", "the coordinator"),
        ("send_file", "the coordinator"),
        ("a_new_tool", "not in a team"),
    ],
)
def test_each_tool_says_who_in_a_team_uses_it(tool, use):
    row = tool_words(tool, IDENTITIES.get(tool), "G-0001")
    assert row["team_use"] == use
    source = (ROOT / "dashboard-app/src/lib/goals.ts").read_text(encoding="utf-8")
    assert {"tool", *row} == fields(source, "GoalToolWords")


def test_the_team_tab_lists_who_uses_each_tool_a_goal_may_be_allowed():
    listed = team_tab.tool_use_rows()
    assert {"label": "Tools of a connected service", "use": "a member"} in listed
    assert len(listed) == len(GRANT_FACTS) + 1 and {"a member", "the coordinator"} == {row["use"] for row in listed}
    source = (ROOT / "dashboard-app/src/lib/team_settings.ts").read_text(encoding="utf-8")
    assert all(set(row) == fields(source, "ToolUse") for row in listed)


def test_a_task_names_a_connected_tool_as_its_service_does():
    assert _tool_label(MAKE) == "make on pics"
    assert _tool_label("web_search") == "Search the web" and _tool_label("mcp__gone__x") == "mcp__gone__x"


@postgres
async def test_the_screen_names_a_tasks_connected_tool_so(runner_env, tmp_path):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE)
    assert not (await assign(w, MAKES, tools=[MAKE, "write_file"]))[1]
    async with w.db.session() as s:
        [view] = await tasks_of(s, w.agent, w.row.id)
    assert _task(view, [], False)["tool_labels"] == ["make on pics", "Read a skill, as a team member", "Write files"]
