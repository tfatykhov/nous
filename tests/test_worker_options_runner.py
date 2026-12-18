"""F123 worker options in the runner: a worker whose row names its tools is offered them and its report, and any other
call is refused with the ``worker_tools`` code, whatever the modes or a goal's lifts say. While the owner's switch is on
the spawn tools' offered copies say what they take."""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock

import pytest
import test_tool_loading_runner_on as loading
import worker_options_baseline as baseline
from f099_support import (
    ScriptedModel,
    build_runner,
    env_factory,  # noqa: F401
    runner_env,  # noqa: F401
    say,
    use,
)

from nous import worker_options
from nous.api import tool_loading
from nous.api.execution_context import ExecutionContext
from nous.api.tool_classes import TOOL_CLASSES
from nous.autonomy import tool_guard
from nous.autonomy.tool_guard import ToolGuard
from nous.cognitive.ledger_store import REFUSAL_CODES
from nous.runtime_config import RuntimeConfig

MODES = [(offered, policy) for offered in baseline.MODES for policy in baseline.MODES]
ROOT = uuid.uuid4()
KINDS = [("subtask", "owner"), ("dag_node", "owner"), ("subtask", "internal_only"), ("scheduled", "owner")]
TOOLS = frozenset({"recall_deep", "read_file", "write_file", "cache_retrieve"})
ALLOWED = TOOLS | {"submit_final_report"}


def _ctx(kind="subtask", authority="owner", worker_tools=TOOLS, **extra) -> ExecutionContext:
    if authority == "internal_only":
        extra = {"intention_id": ROOT, "root_intention_id": ROOT, **extra}
    return ExecutionContext(kind=kind, session_id="subtask-1", authority=authority, worker_tools=worker_tools, **extra)


def _runner(offered_mode="warn", policy_mode="warn"):
    return baseline.runner(tool_offered_set_enforcement_mode=offered_mode, tool_context_policy_mode=policy_mode)


def _refusal(runner, ctx, tool, **tool_input):
    offered = frozenset(TOOL_CLASSES) | {tool}  # even a call whose name was in the offered set
    return runner._authorize_tool_call(ctx, tool, offered, "s", tool_input)


# ---- the floor --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("offered_mode", "policy_mode"), MODES)
@pytest.mark.parametrize(("kind", "authority"), KINDS)
def test_unlisted_tool_is_refused_in_every_mode(kind, authority, offered_mode, policy_mode):
    runner = _runner(offered_mode, policy_mode)
    for tool in [*sorted(set(TOOL_CLASSES) - ALLOWED), "mcp__snow__read", "not_a_tool"]:
        refusal = _refusal(runner, _ctx(kind, authority), tool)
        assert refusal is not None and refusal.code == "worker_tools", tool
        assert f"'{tool}' is not available in this task" in refusal.text


@pytest.mark.parametrize(("offered_mode", "policy_mode"), MODES)
def test_the_listed_tools_run(offered_mode, policy_mode):
    runner = _runner(offered_mode, policy_mode)
    for tool in sorted(ALLOWED):
        assert _refusal(runner, _ctx(), tool) is None, tool


def test_a_locked_worker_may_only_report():
    runner = _runner("off", "off")
    for tool in TOOL_CLASSES:
        refusal = _refusal(runner, _ctx(worker_tools=worker_options.LOCKED), tool)
        assert (refusal is None) is (tool == "submit_final_report"), tool
        assert refusal is None or refusal.code == "worker_tools"


def test_a_goals_lifts_reopen_nothing():
    runner = _runner("off", "off")
    runner.set_goal_lift(lambda ctx, tool: True)
    ctx = _ctx("subtask", "internal_only")
    for lifted, commands in ((True, False), (True, True), (False, True)):
        for tool in ("send_email", "bash", "web_search"):
            refusal = runner._authorize_checks(
                ctx, tool, frozenset(TOOL_CLASSES), "s", {}, lifted=lifted, commands=commands
            )
            assert refusal is not None and refusal.code == "worker_tools", tool
    refusal, was_lifted, was_commands = runner._authorize_lifted(ctx, "bash", frozenset(TOOL_CLASSES), "s", {})
    assert refusal.code == "worker_tools" and not was_lifted and not was_commands


def test_the_other_floors_still_hold_a_listed_tool():
    runner = _runner("off", "off")
    tool_guard.install(ToolGuard(denied=frozenset({"read_file"})))
    assert _refusal(runner, _ctx(), "read_file").code == "tool_guard"
    tool_guard.install(ToolGuard())
    # an internal_only turn is refused a tool it was not offered
    refusal = runner._authorize_tool_call(_ctx("subtask", "internal_only"), "read_file", frozenset(), "s", {})
    assert refusal.code == "internal_only"
    runner.set_cancelled_roots(lambda root: root == ROOT)
    assert _refusal(runner, _ctx("subtask", "internal_only"), "read_file").code == "root_cancelled"


def test_the_floor_does_not_read_the_switch():
    """A turn that is already running keeps its tools when the setting is off."""
    runner = baseline.runner()
    assert runner._settings.worker_options_mode == "off"
    assert _refusal(runner, _ctx(), "bash").code == "worker_tools"
    assert baseline.offered(runner, _ctx()) == [
        n for n in baseline.offered(runner, _ctx(worker_tools=None)) if n in ALLOWED
    ]


def test_a_listed_tool_gets_what_the_turn_gets_today():
    """The list only narrows: an owner-authority task may write anywhere, an internal one only where it could."""
    runner = _runner("off", "off")
    assert _refusal(runner, _ctx(), "write_file", path="notes.md") is None
    refusal = _refusal(runner, _ctx("subtask", "internal_only"), "write_file", path="notes.md", content="x")
    assert refusal.code == "internal_only"


# ---- the offered tools ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "authority"), KINDS)
def test_only_the_listed_tools_are_offered(kind, authority):
    runner = _runner()
    usual = baseline.offered(runner, _ctx(kind, authority, worker_tools=None))
    assert set(usual) - ALLOWED
    assert baseline.offered(runner, _ctx(kind, authority)) == [name for name in usual if name in ALLOWED]


def test_the_report_a_turn_adds_is_offered_after_them():
    runner = _runner()
    runner._dispatcher.unregister("submit_final_report")  # a per-turn tool in production
    extra = {"submit_final_report": ({"name": "submit_final_report", "input_schema": {}}, MagicMock())}
    tools = runner._offered_tools(
        _ctx(worker_tools=worker_options.LOCKED),
        "task",
        is_subtask=True,
        tool_filter=None,
        refuse_active=False,
        extra_tools=extra,
    )
    assert [tool["name"] for tool in tools] == ["submit_final_report"]


def test_tool_loading_sends_a_turn_of_core_tools_in_full():
    """Every tool of such a list is kept, so there is nothing to defer."""
    config = tool_loading.ToolLoadingConfig(mode=tool_loading.MODE_ON, kinds=frozenset(tool_loading.KINDS))
    tools = [{"name": name} for name in sorted(ALLOWED)]
    model = sorted(tool_loading.DEFERRING_MODELS)[0]
    assert tool_loading.why_not(config, tools, deferring_client=True, model=model) == tool_loading.WHY_NOTHING


@pytest.fixture
def loading_on():
    """Tool loading On for every kind of call, for the agent of ``test_tool_loading_runner_on``."""
    RuntimeConfig.reset()
    loading._on()
    yield
    RuntimeConfig.reset()


async def test_with_tool_loading_on_a_listed_deferred_tool_loads_and_runs_and_an_unlisted_one_does_not(loading_on):
    listed = {"recall_deep", "list_decisions"}
    assert "list_decisions" not in tool_loading.DEFAULT_CORE
    turn = await loading._turn(
        "subtask",
        [
            [(tool_loading.LOADER_NAME, {"names": ["list_decisions", "send_email"]})],
            [("list_decisions", {}), ("send_email", {"to": "a"})],
            [("send_email", {"to": "a"}), ("bash", {"command": "ls"})],
        ],
        context=_ctx(worker_tools=frozenset(listed)),
        offered=(*loading.OFFERED, "list_decisions"),
    )
    tools = {tool["name"]: tool for tool in turn.sent[0]["tools"]}
    assert set(tools) == {*listed, tool_loading.LOADER_NAME}
    assert (
        tools["list_decisions"]["defer_loading"] is True
        and "send_email" not in tools[tool_loading.LOADER_NAME]["description"]
    )
    blocks = [block for message in turn.sent[1]["messages"] for block in message["content"] if isinstance(block, dict)]
    results = [block["content"] for block in blocks if block["type"] == "tool_result"]
    loaded = [part["tool_name"] for part in results[0] if part["type"] == "tool_reference"]
    assert loaded == ["list_decisions"]
    assert turn.dispatched == ["list_decisions"]
    said = str(turn.sent[-1]["messages"])
    assert "'send_email' is not available in this task" in said and "'bash' is not available in this task" in said


# ---- what a chat turn is offered ----------------------------------------------------------------------------------


def _spawn_defs(runner) -> dict[str, dict]:
    ctx = ExecutionContext(kind="interactive", session_id="telegram-1")
    tools = runner._offered_tools(ctx, "task", is_subtask=False, tool_filter=None, refuse_active=False)
    return {tool["name"]: tool for tool in tools if tool["name"] in ("spawn_task", "schedule_task")}


async def test_the_switch_shows_at_the_next_turn_and_leaves_no_trace_when_it_is_off(env_factory):  # noqa: F811
    env = await env_factory(ANTHROPIC_API_KEY="test-key", subtask_hardening_enabled=True)
    runner, _cognitive, dispatcher = build_runner(env, ScriptedModel())
    off = _spawn_defs(runner)
    registered = {tool["name"]: tool for tool in dispatcher.available_tools("task")}
    assert off == {name: registered[name] for name in off}
    baseline.options_on(env.settings)
    on = _spawn_defs(runner)
    assert {"persona", "only_tools"} <= set(on["spawn_task"]["input_schema"]["properties"])
    assert on == _spawn_defs(runner)  # the same bytes each time
    env.settings._worker_models = ("claude-other",)
    assert on == _spawn_defs(runner)
    env.settings._worker_options_mode = "off"
    assert _spawn_defs(runner) == off
    runner._api_shared = True
    await runner.close()


# ---- through a real turn ------------------------------------------------------------------------------------------


class _Ledger:
    """A durable ledger that keeps the refusal codes it is given and rejects an unknown one, as the real one does."""

    def __init__(self) -> None:
        self.blocked: list[str] = []

    async def record_blocked(self, **kwargs):
        if kwargs["refused_by"] not in REFUSAL_CODES:
            raise ValueError(f"unknown refusal code {kwargs['refused_by']!r}")
        self.blocked.append(kwargs["refused_by"])

    def __getattr__(self, name):  # any other ledger call is not part of this test
        async def nothing(*args, **kwargs):
            return None

        return nothing


def _recording_tool(env, name: str) -> list[dict]:
    calls: list[dict] = []

    async def handler(**kwargs):
        calls.append(kwargs)
        return {"content": [{"type": "text", "text": "40 cm"}]}

    env.dispatcher.register(name, handler, {"type": "object", "properties": {"query": {"type": "string"}}})
    return calls


async def test_an_unlisted_tool_does_not_run_in_a_real_turn_and_a_listed_one_does(runner_env):  # noqa: F811
    env = await runner_env(
        [use("web_fetch", query="snow"), use("web_search", query="snow")],
        [say("I stop.")],
        tool_offered_set_enforcement_mode="warn",
        tool_context_policy_mode="warn",
    )
    fetched, searched = _recording_tool(env, "web_fetch"), _recording_tool(env, "web_search")
    ledger = _Ledger()
    env.runner.set_ledger_store(ledger)
    await env.runner.run_turn(
        "subtask-1", "look", is_background=True, is_subtask=True, context=_ctx(worker_tools=frozenset({"web_search"}))
    )
    assert fetched == [] and searched == [{"query": "snow"}] and ledger.blocked == ["worker_tools"]
    assert [tool["name"] for tool in env.model.calls[0]["tools"]] == ["web_search"]
    assert "'web_fetch' is not available in this task" in str(env.model.calls[-1]["messages"])


async def test_a_row_without_options_runs_the_same_call(env_factory):  # noqa: F811
    env = await env_factory(result_inbox_enabled=True, intentions_enabled=True, ANTHROPIC_API_KEY="test-key")
    env.model = ScriptedModel([use("write_file", query="snow")], [say("Done.")])
    runner, _cognitive, env.dispatcher = build_runner(env, env.model)
    written = _recording_tool(env, "write_file")
    await runner.run_turn("subtask-2", "look", is_background=True, is_subtask=True, context=_ctx(worker_tools=None))
    assert written == [{"query": "snow"}]
    runner._api_shared = True
    await runner.close()


def test_preview_filters_by_child_grant_and_guard(monkeypatch):
    runner = _runner()
    ctx = _ctx(authority="internal_only", worker_tools=frozenset({"browser_task", "read_file"}))
    assert runner.missing_worker_tools(ctx, "task") == {"browser_task"}
    runner.set_goal_lift(lambda c, name: c.root_intention_id == ROOT and name == "browser_task")
    assert not runner.missing_worker_tools(ctx, "task")
    monkeypatch.setattr(tool_guard, "current", lambda: ToolGuard(locked={"browser_task"}))
    assert runner.missing_worker_tools(ctx, "task") == {"browser_task"}
