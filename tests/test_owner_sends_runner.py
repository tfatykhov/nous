"""Owner-only sends in the runner: with the owner's switch off the runner offers and refuses exactly what is recorded;
with it on, an internal_only turn is offered send_file and send_email and may make a send to the owner alone, in every
enforcement mode, while every other check still refuses what it did, and the switch, the addresses and the file are
read again right before the call runs."""

from __future__ import annotations

import itertools
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from f099_support import (
    env_factory,  # noqa: F401
    register_send_email,
    runner_env,  # noqa: F401
    say,
    use,
)
from goal_grants_baseline import MODES, build, collect, contexts, load, settings_for, stated_difference
from test_f099_observed_state import FREE, SETTINGS

from nous.api import tool_policy
from nous.api.execution_context import FOREGROUND_KINDS, ExecutionContext
from nous.api.runner import AgentRunner
from nous.api.telegram_tools import _SEND_FILE_SCHEMA, create_send_file_tool
from nous.api.tools import ToolDispatcher
from nous.autonomy import tool_guard
from nous.autonomy.offered import PLACES, context_for, why_not_offered
from nous.autonomy.tool_guard import ToolGuard
from nous.brain import continuation
from nous.goals.charter import TOOLS_RULE, ToolLine, build_session_task, tools_section
from nous.handlers.continuation_runner import ContinuationRunner, build_arrival_prompt

OWN = "dana@example.com"
EMAIL = {"to": OWN, "subject": "Snow", "body": "40 cm overnight."}
OTHER = {**EMAIL, "cc": "kim@example.com"}
SEND_TOOLS = {"send_file", "send_email"}
INTERNAL_KINDS = (
    "subtask", "dag_node", "scheduled", "continuation", "heartbeat_check", "heartbeat_callback", "dag_summary",
    "background", "agent_action",
)  # fmt: skip


def _turn_on(settings, addresses=(OWN,)) -> None:
    settings._owner_sends_mode = "on"
    settings._owner_addresses = tuple(addresses)


@pytest.fixture(autouse=True)
def no_guard():
    saved = tool_guard.current()
    tool_guard.install(None)
    yield
    tool_guard.install(saved)


@pytest.fixture
def world(tmp_path):
    """A runner over every classified tool with the switch on, one address, and a report in the workspace."""
    (tmp_path / "ws").mkdir()
    workspace = (tmp_path / "ws").resolve()
    (workspace / "report.txt").write_text("r")
    runner, settings = build(str(workspace))
    _turn_on(settings)
    return SimpleNamespace(runner=runner, settings=settings, report=str(workspace / "report.txt"), workspace=workspace)


def _ctx(kind: str, authority: str = "internal_only", **extra) -> ExecutionContext:
    root = uuid.uuid4()
    return ExecutionContext(
        kind=kind,
        authority=authority,
        session_id="subtask-1",
        **{"intention_id": root, "root_intention_id": root, **extra},
    )


def _offered(w, ctx, **over) -> frozenset[str]:
    values = {"is_subtask": ctx.kind in ("subtask", "dag_node"), "tool_filter": None, "refuse_active": False, **over}
    return frozenset(tool["name"] for tool in w.runner._offered_tools(ctx, "task", **values))


def _refusal(w, ctx, tool, call, offered=None):
    return w.runner._authorize_tool_call(
        ctx, tool, _offered(w, ctx) if offered is None else offered, ctx.session_id, dict(call)
    )


# ---- off ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("checks", ["off", "on"])
def test_with_the_switch_off_the_runner_offers_and_refuses_as_recorded(checks):
    """The record is of the runner before the switch existed. Saved addresses alone change nothing, and neither does
    the owner's other switch (checked requests)."""

    def prepare(runner: AgentRunner) -> None:
        runner._settings._owner_addresses = (OWN,)
        runner._settings._request_checks_mode = checks

    _commit, baseline = load()
    assert stated_difference(collect(prepare), baseline) == baseline


def test_with_the_switch_off_a_send_to_the_owner_is_refused_as_before(world):
    world.settings._owner_sends_mode = "off"
    for kind in INTERNAL_KINDS:
        ctx = _ctx(kind)
        assert not _offered(world, ctx) & SEND_TOOLS
        text = "Tool error: 'send_email' is not allowed in this turn (external)."
        assert _refusal(world, ctx, "send_email", EMAIL, frozenset({"send_email"})).text == text


# ---- on: what changes, and what does not -------------------------------------------------------------------------


@pytest.mark.parametrize("checks", ["off", "on"])
def test_the_switch_changes_only_the_two_tools_and_only_in_internal_turns(checks):
    def prepare(runner: AgentRunner) -> None:
        _turn_on(runner._settings)
        runner._settings._request_checks_mode = checks

    _commit, baseline = load()
    on = collect(prepare)
    for key, names in on["offered"].items():
        before = set(baseline["offered"][key])
        added = SEND_TOOLS if key.split("|")[1] == "internal_only" else set()
        assert set(names) == before | added, key
    changed = {key for key in on["calls"] if on["calls"][key] != baseline["calls"][key]}
    assert changed
    for key in changed:
        _kind, authority, _root, tool, _index = key.split("|")
        assert authority == "internal_only" and tool in SEND_TOOLS, key
        # The recorded inputs name no recipient and no file: each is still refused, where an internal turn refused it.
        assert all(on["calls"][key]["auth"].values()) is all(baseline["calls"][key]["auth"].values()), key
    assert on["auth_shell_off"] == baseline["auth_shell_off"]


@pytest.mark.parametrize("kind", INTERNAL_KINDS)
def test_a_send_to_the_owner_is_offered_and_allowed_in_every_mode(world, kind):
    ctx = _ctx(kind)
    assert SEND_TOOLS <= _offered(world, ctx)
    for offered_mode, policy_mode in itertools.product(MODES, MODES):
        object.__setattr__(world.settings, "tool_offered_set_enforcement_mode", offered_mode)
        object.__setattr__(world.settings, "tool_context_policy_mode", policy_mode)
        assert _refusal(world, ctx, "send_email", {**EMAIL, "attachments": world.report}) is None
        assert _refusal(world, ctx, "send_file", {"file_path": world.report}) is None
        assert _refusal(world, ctx, "send_email", OTHER).code == "internal_only"
        assert _refusal(world, ctx, "browser_task", {}, frozenset({"browser_task"})).code == "internal_only"


def test_a_send_to_the_owner_is_no_context_policy_deviation(world):
    """A decision turn's own row is local: an allowed send is not written down as a break of it."""
    events = []
    world.runner._log_f026_decision = lambda event, data, **kw: events.append((event, data))
    assert _refusal(world, _ctx("continuation"), "send_email", EMAIL) is None
    assert events == []


@pytest.mark.parametrize(
    ("tool", "call", "code"),
    [
        ("send_email", OTHER, "owner_recipient"),
        ("send_email", {**EMAIL, "attachments": ["/etc/hostname"]}, "owner_file"),
        ("send_file", {"file_path": "/etc/hostname"}, "owner_file"),
        ("send_file", {"file_path": "REPORT", "chat_id": "4242"}, "owner_chat"),
        ("send_file", {"file_path": "REPORT", "cleanup": True}, "owner_cleanup"),
    ],
)
def test_the_refusal_names_the_rule_and_what_would_be_allowed(world, tool, call, code):
    call = {key: world.report if value == "REPORT" else value for key, value in call.items()}
    ctx = _ctx("continuation")
    refusal = _refusal(world, ctx, tool, call)
    hint = tool_policy.owner_send_hint(ctx, tool, str(world.workspace), code, (OWN,))
    assert refusal.text == f"Tool error: '{tool}' is not allowed in this turn ({code}). {hint}"


def test_the_switch_and_the_addresses_are_read_at_each_call(world):
    ctx = _ctx("subtask")
    offered = _offered(world, ctx)
    fork = world.runner.fork(MagicMock())
    assert _refusal(world, ctx, "send_email", EMAIL) is None
    world.settings._owner_addresses = ("other@example.com",)
    assert "owner_recipient" in _refusal(world, ctx, "send_email", EMAIL).text
    world.settings._owner_sends_mode = "off"
    assert not _offered(world, ctx) & SEND_TOOLS
    assert "(external)" in _refusal(world, ctx, "send_email", EMAIL, offered).text
    forked = SimpleNamespace(runner=fork)
    assert not _offered(forked, ctx) & SEND_TOOLS
    _turn_on(world.settings)
    assert SEND_TOOLS <= _offered(forked, ctx)


def test_the_refusal_says_when_no_address_is_saved(world):
    world.settings._owner_addresses = ()
    refusal = _refusal(world, _ctx("subtask"), "send_email", EMAIL)
    assert refusal.text.endswith("send_email may send to nobody now: the owner has saved no address of theirs.")


# ---- what still refuses ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "guard",
    [
        ToolGuard(denied=frozenset(SEND_TOOLS)),
        ToolGuard(locked=frozenset(SEND_TOOLS)),
        ToolGuard(hold_all=True),
    ],
    ids=["not allowed by the owner", "locked by the host", "settings not read"],
)
def test_a_tool_the_guard_holds_stays_held(world, guard):
    tool_guard.install(guard)
    for kind in ("continuation", "subtask", "dag_node", "scheduled"):
        ctx = _ctx(kind)
        assert not _offered(world, ctx) & SEND_TOOLS
        for tool, call in (("send_email", EMAIL), ("send_file", {"file_path": world.report})):
            assert _refusal(world, ctx, tool, call, frozenset({tool})).code == "tool_guard"


def test_a_cancelled_root_is_refused_first(world):
    world.runner.set_cancelled_roots(lambda root: True)
    assert _refusal(world, _ctx("subtask"), "send_email", EMAIL).code == "root_cancelled"


def test_a_call_that_was_not_offered_a_censor_and_a_filter_still_take_it_away(world):
    ctx = _ctx("subtask")
    assert "(not_offered)" in _refusal(world, ctx, "send_email", EMAIL, frozenset({"web_search"})).text
    assert not _offered(world, ctx, refuse_active=True) & SEND_TOOLS
    assert _offered(world, ctx, tool_filter=["web_search"]) == {"web_search"}


def test_a_triage_turn_and_an_undoable_step_still_may_not_send(world):
    assert _refusal(world, _ctx("heartbeat_triage"), "send_email", EMAIL).code == "context_policy"
    refusal = _refusal(world, _ctx("dag_node", undoable=True), "send_email", EMAIL)
    assert "not_compensable" in refusal.text


def test_a_send_is_one_to_the_owner_only_in_an_internal_turn_and_when_the_guard_does_not_hold_it(world):
    turn, owner_turn = _ctx("subtask"), _ctx("subtask", "owner")
    assert world.runner.sends_to_owner(turn, "send_email", EMAIL) is True
    assert world.runner.sends_to_owner(owner_turn, "send_email", EMAIL) is False
    assert world.runner.sends_to_owner(turn, "send_email", OTHER) is False
    assert world.runner.sends_to_owner(turn, "bash", {"command": "ls"}) is False
    tool_guard.install(ToolGuard(denied=frozenset({"send_email"})))
    assert world.runner.sends_to_owner(turn, "send_email", EMAIL) is False


def test_a_turn_with_the_owners_authority_is_untouched(world):
    for key, ctx in contexts("send_email"):
        if ctx.authority != "owner" or ctx.kind == "approved_action":
            continue
        on = [_refusal(world, ctx, "send_email", call) for call in (EMAIL, OTHER)]
        world.settings._owner_sends_mode = "off"
        off = [_refusal(world, ctx, "send_email", call) for call in (EMAIL, OTHER)]
        world.settings._owner_sends_mode = "on"
        assert on == off, key
        assert (ctx.kind in FOREGROUND_KINDS) <= (on == [None, None]), key


def test_a_goals_grant_still_reaches_another_recipient(world):
    ctx = _ctx("subtask")
    assert _refusal(world, ctx, "send_email", OTHER) is not None
    world.runner.set_goal_lift(lambda turn, tool: tool == "send_email")
    assert _refusal(world, ctx, "send_email", OTHER) is None
    assert _refusal(world, ctx, "send_email", EMAIL) is None
    assert "(grant_file)" in _refusal(world, ctx, "send_email", {**OTHER, "attachments": world.report}).text
    assert _refusal(world, ctx, "send_email", {**EMAIL, "attachments": world.report}) is None


# ---- right before the call runs ----------------------------------------------------------------------------------


def _at_dispatch(w, tool, call, *, lifted=False):
    refused, _lift, _commands = w.runner._lift_at_dispatch(
        _ctx("subtask"), tool, dict(call), lifted=lifted, commands=False, owner_send=True
    )
    return refused


def test_the_switch_the_address_and_the_file_are_asked_again_before_the_call_runs(world):
    ended = tool_policy.OWNER_SEND_ENDED_REFUSAL
    file_call = {"file_path": world.report}
    assert _at_dispatch(world, "send_email", EMAIL) is None and _at_dispatch(world, "send_file", file_call) is None
    world.settings._owner_addresses = ()
    assert _at_dispatch(world, "send_email", EMAIL) == ended.format(tool="send_email")
    (world.workspace / "report.txt").unlink()
    assert _at_dispatch(world, "send_file", file_call) == ended.format(tool="send_file")
    (world.workspace / "report.txt").write_text("r")
    world.settings._owner_sends_mode = "off"
    assert _at_dispatch(world, "send_file", file_call) == ended.format(tool="send_file")
    # A goal's grant that still holds lets it run.
    world.runner.set_goal_lift(lambda turn, tool: True)
    assert _at_dispatch(world, "send_email", EMAIL, lifted=True) is None


def test_a_grant_that_ends_does_not_stop_a_send_to_the_owner(world):
    assert _at_dispatch(world, "send_email", EMAIL, lifted=True) is None  # no hook: the grant has ended
    assert _at_dispatch(world, "send_email", OTHER, lifted=True) is not None


async def _turn(env) -> None:
    root = uuid.uuid4()
    ctx = ExecutionContext(
        kind="subtask", authority="internal_only", session_id="subtask-91", intention_id=root, root_intention_id=root
    )
    await env.runner.run_turn("subtask-91", "send the note", is_background=True, is_subtask=True, context=ctx)


@pytest.mark.postgres_only
async def test_a_real_task_mails_the_owner_and_nobody_else(runner_env):  # noqa: F811
    env = await runner_env([use("send_email", **OTHER)], [use("send_email", **EMAIL)], [say("Sent.")])
    calls = register_send_email(env)
    _turn_on(env.settings)
    await _turn(env)
    assert calls == [EMAIL]
    assert "send_email" in [tool["name"] for tool in env.model.calls[0]["tools"]]
    assert "(owner_recipient)" in str(env.model.calls[1]["messages"])


@pytest.mark.postgres_only
async def test_a_real_task_with_the_switch_off_mails_nobody(runner_env):  # noqa: F811
    env = await runner_env([use("send_email", **EMAIL)], [say("I stop.")])
    calls = register_send_email(env)
    env.settings._owner_addresses = (OWN,)
    await _turn(env)
    assert calls == []
    assert "send_email" not in [tool["name"] for tool in env.model.calls[0]["tools"]]


@pytest.mark.postgres_only
async def test_a_real_task_sends_a_file_of_the_workspace_to_the_configured_chat(runner_env, tmp_path):  # noqa: F811
    workspace = (tmp_path / "ws").resolve()
    (workspace / "research").mkdir(parents=True)
    (workspace / "research" / "report.txt").write_bytes(b"the weekly report")
    path = str(workspace / "research" / "report.txt")
    env = await runner_env(
        [use("send_file", file_path=path)],
        [say("Sent.")],
        workspace_dir=str(workspace),
        telegram_bot_token="test-bot",
        telegram_chat_id="4242",
    )
    uploads: list[bytes] = []

    def telegram(request: httpx.Request) -> httpx.Response:
        uploads.append(request.read())
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    _turn_on(env.settings, ())
    async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as client:
        env.dispatcher.register("send_file", create_send_file_tool(env.settings, client), _SEND_FILE_SCHEMA)
        await _turn(env)
    assert len(uploads) == 1 and b"the weekly report" in uploads[0] and b"4242" in uploads[0]


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["switch", "address"])
async def test_a_call_authorized_before_the_change_does_not_run_after_it(runner_env, change):  # noqa: F811
    from nous.cognitive.action_gate import GateResult

    env = await runner_env([use("send_email", **EMAIL)], [say("I stop.")])
    calls = register_send_email(env)
    _turn_on(env.settings)

    class Slow:
        async def check(self, tool_name, tool_input, ledger, user_message=""):
            if change == "switch":
                env.settings._owner_sends_mode = "off"
            else:
                env.settings._owner_addresses = ()
            return GateResult(approved=True, reason="fine")

    env.runner._action_gate = Slow()
    await _turn(env)
    assert calls == []
    assert tool_policy.OWNER_SEND_ENDED_REFUSAL.format(tool="send_email") in str(env.model.calls[1]["messages"])


# ---- the screen's words and the decision turn's prompt -------------------------------------------------------------


@pytest.mark.parametrize("place", PLACES, ids=lambda place: place.key)
@pytest.mark.parametrize("on", [False, True])
def test_the_tools_screen_says_what_the_runner_offers(world, place, on):
    world.settings._owner_sends_mode = "on" if on else "off"
    offered = _offered(world, context_for(place), is_subtask=place.is_subtask)
    for name in SEND_TOOLS:
        why = why_not_offered(place, name, lineage_shell=True, owner_sends=on)
        assert (why is None) is (name in offered), name


def _prompt(**over) -> str:
    claim = continuation.Claim(
        root_id=uuid.UUID(int=1),
        claim_token=uuid.UUID(int=2),
        intentions=(),
        deepest=None,
        inbox_rows=(),
    )
    return build_arrival_prompt(claim, (), (), FREE, SETTINGS, **over)


def test_the_decision_turns_prompt_says_what_it_may_send_only_with_the_switch_on():
    off = _prompt()
    assert _prompt(owner_sends=[]) == off and "One exception" not in off
    on = _prompt(owner_sends=["send_email", "send_file"])
    line = (
        "One exception: you may send to the owner alone with send_email and send_file without asking (mail to their "
        "own addresses, a file of the workspace to their chat)."
    )
    assert [text for text in on.split("\n") if text not in off.split("\n")] == [line]
    # One tool: its own words only.
    assert "with send_file without asking (a file of the workspace to their chat)." in _prompt(
        owner_sends=["send_file"]
    )
    assert "send_email without asking (mail to their own addresses)." in _prompt(owner_sends=["send_email"])


def test_a_goals_tools_section_names_the_sends_before_its_rule_and_only_with_the_switch_on():
    line = (
        "Sending to the owner alone needs no such grant: send_email and send_file may send to the owner without asking."
    )
    many = [ToolLine(f"mcp__{'x' * 90}__{n:02d}{'y' * 100}", "does") for n in range(20)]
    for tools in ([], [ToolLine("browser_task", "act on web pages")], many):
        off = tools_section(tools)
        assert tools_section(tools, []) == off and "Sending to the owner" not in off
        assert tools_section(tools, ["send_email", "send_file"]) == off.replace(TOOLS_RULE, f"{line}\n{TOOLS_RULE}")


@pytest.mark.parametrize("on", [False, True])
def test_a_goals_task_and_block_carry_the_line_only_where_they_carry_the_section(on):
    from test_goal_tool_grants_charter import _block, _goal

    def task(**over):
        return build_session_task(_goal(), [], [], spent=1000, day_spent=200, **over)

    sends = ["send_file"] if on else []
    for render in (task, _block):
        assert ("Sending to the owner alone" in render(tools=[], owner_sends=sends)) is on
        assert render(tools=None, owner_sends=sends) == render(tools=None)
        if not on:
            assert render(tools=[], owner_sends=sends) == render(tools=[])


def test_the_prompt_names_only_a_tool_the_turn_can_use(tmp_path):
    settings = settings_for(str(tmp_path))
    for field, value in {"email_user": "nous@example.com", "telegram_bot_token": "test-bot"}.items():
        object.__setattr__(settings, field, value)
    dispatcher = ToolDispatcher()
    for name in SEND_TOOLS:
        dispatcher.register(name, MagicMock(), {"type": "object", "properties": {}})
    runner = ContinuationRunner.__new__(ContinuationRunner)
    runner._settings, runner._dispatcher = settings, dispatcher
    assert runner._owner_sends("intent-1") == []
    _turn_on(settings)
    assert runner._owner_sends("intent-1") == ["send_email", "send_file"]
    settings._owner_addresses = ()
    assert runner._owner_sends("intent-1") == ["send_file"]
    tool_guard.install(ToolGuard(denied=frozenset({"send_file"})))
    assert runner._owner_sends("intent-1") == []
    tool_guard.install(None)
    dispatcher.unregister("send_file")
    assert runner._owner_sends("intent-1") == []


def test_a_send_tool_that_is_not_registered_is_not_named(tmp_path):
    """Goal prompts must match the sends available outside the interactive owner chat."""
    from nous.api.telegram_tools import register_telegram_tools

    settings = settings_for(str(tmp_path))
    _turn_on(settings)
    for email_user, token, named in (
        ("", "", []),
        ("nous@example.com", "", ["send_email"]),
        ("", "test-bot", ["send_file"]),
        ("nous@example.com", "test-bot", ["send_email", "send_file"]),
    ):
        object.__setattr__(settings, "email_user", email_user)
        object.__setattr__(settings, "telegram_bot_token", token)
        assert tool_guard.owner_send_tools(settings, "subtask", None) == named
        dispatcher = ToolDispatcher()
        register_telegram_tools(dispatcher, settings, MagicMock())
        assert [t["name"] for t in dispatcher.available_tools("task")] == (["send_file"] if token else [])
    assert set(tool_guard.OWNER_SEND_NEEDS) == tool_policy.OWNER_SEND_TOOLS
    source = (Path(tool_guard.__file__).parents[1] / "main.py").read_text(encoding="utf-8")
    assert re.search(r"if settings\.email_user:\s+from nous\.api\.\w+ import register_email_tools\b", source)
    assert "register_telegram_tools(dispatcher, settings, web_http)" in source
