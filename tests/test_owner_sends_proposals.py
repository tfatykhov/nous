"""The owner's two switches on the proposal side. Owner-only sends: a decision turn is told to make a send to the owner
itself. Checked requests: a proposed call that could not run goes back to the model (an unknown argument, a time that
cannot be read, a file that is not there), and a proposed schedule says what its runs may do, on the owner's card and in
the reply. Each works with the other off, and with one off its part is exactly as before."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from f099_support import (
    CONT,
    SEND_EMAIL_SCHEMA,
    claimed,
    commit_ask,
    env_factory,  # noqa: F401
    inbox_rows,
    make_root,
    proposal_row,
    record,
    runner_env,  # noqa: F401
    stage,
    use,
)
from goal_grants_baseline import build
from sqlalchemy import select
from test_f099_phase2d_propose import _ask, _cont
from test_f099_phase2d_publisher import _env, _http, _later, _payload, _plain_length, _publisher
from test_f099_phase3a_builders import _proposal

from nous.api import telegram_tools
from nous.api.builtin_tools import register_builtin_tools
from nous.api.email_tools import register_email_tools
from nous.api.execution_context import ExecutionContext
from nous.api.telegram_tools import register_telegram_tools
from nous.api.tools import ToolDispatcher, register_subtask_tools, schedule_problem
from nous.autonomy import tool_guard
from nous.autonomy.tool_guard import ToolGuard
from nous.brain import continuation
from nous.handlers.continuation_publisher import render_proposal_html
from nous.handlers.continuation_runner import ArrivalState, make_propose_action_executor
from nous.storage.models import IntentionProposal

OWN = "dana@example.com"
LINE = "Each scheduled run uses the tools and permissions allowed when it starts."
EMAIL = {"to": OWN, "subject": "Snow", "body": "40 cm overnight."}
OTHER = {**EMAIL, "to": "kim@example.com"}
SCHEDULE = {"task": "Look at the snow report.", "every": "daily at 8am"}


@pytest.fixture(autouse=True)
def no_guard():
    saved = tool_guard.current()
    tool_guard.install(None)
    yield
    tool_guard.install(saved)


@pytest.fixture
def world(tmp_path):
    """The real send tools, schedule_task and bash on a dispatcher, a runner over it, and a report in the workspace."""
    (tmp_path / "ws").mkdir()
    workspace = (tmp_path / "ws").resolve()
    (workspace / "report.txt").write_text("r")
    runner, settings = build(str(workspace))
    for name, value in {"email_tool_enabled": True, "email_max_attachment_mb": 1, "telegram_bot_token": "test"}.items():
        object.__setattr__(settings, name, value)
    dispatcher = ToolDispatcher()
    register_email_tools(dispatcher, settings)
    register_telegram_tools(dispatcher, settings, MagicMock())
    register_subtask_tools(dispatcher, MagicMock(), settings)
    register_builtin_tools(dispatcher, settings)
    runner.set_dispatcher(dispatcher)
    return SimpleNamespace(
        runner=runner,
        settings=settings,
        dispatcher=dispatcher,
        workspace=workspace,
        report=str(workspace / "report.txt"),
    )


def _switch(settings, *, sends: bool = False, checks: bool = False) -> None:
    settings._owner_sends_mode = "on" if sends else "off"
    settings._owner_addresses = (OWN,)
    settings._request_checks_mode = "on" if checks else "off"


COMBINATIONS = [(sends, checks) for sends in (False, True) for checks in (False, True)]
combinations = pytest.mark.parametrize(
    ("sends", "checks"), COMBINATIONS, ids=[f"sends={s}-checks={c}" for s, c in COMBINATIONS]
)


def _executor(world):
    root = uuid.uuid4()
    ctx = ExecutionContext(
        kind="continuation",
        authority="internal_only",
        session_id="intent-1",
        intention_id=root,
        root_intention_id=root,
    )
    staged: list[tuple[str, dict]] = []

    async def fake_stage(tool, arguments, rationale):
        staged.append((tool, arguments))
        return uuid.uuid4()

    propose = make_propose_action_executor(
        ArrivalState(),
        ctx=ctx,
        dispatcher=world.dispatcher,
        stage=fake_stage,
        lineage_shell=True,
        workspace_dir=str(world.workspace),
        sends_to_owner=lambda tool, args: world.runner.sends_to_owner(ctx, tool, args) is True,
        settings=world.settings,
    )

    async def call(tool, arguments):
        return await propose(tool=tool, arguments=arguments, rationale="They asked.")

    return call, staged


# ---- a send to the owner is not a proposal ---------------------------------------------------------------------


@pytest.mark.parametrize("checks", [False, True])
async def test_a_send_to_the_owner_is_the_turns_own_to_make_and_another_is_staged(world, checks):
    _switch(world.settings, sends=True, checks=checks)
    call, staged = _executor(world)
    for tool, arguments in (
        ("send_email", EMAIL),
        ("send_email", {**EMAIL, "attachments": [world.report]}),
        ("send_file", {"file_path": world.report}),
    ):
        text, is_error = await call(tool, arguments)
        assert is_error and "goes only to the owner" in text and "call it yourself" in text
    assert staged == []
    for tool, arguments in (
        ("send_email", OTHER),
        ("send_email", {**EMAIL, "cc": "kim@example.com"}),
        ("send_file", {"file_path": world.report, "cleanup": True}),
        ("send_file", {"file_path": world.report, "chat_id": "4242"}),
    ):
        text, is_error = await call(tool, arguments)
        assert not is_error, text
    assert len(staged) == 4


async def test_a_send_to_the_owner_that_the_guard_holds_may_still_be_proposed(world):
    """The turn may not make the call itself, and an approved action is the owner's own act."""
    _switch(world.settings, sends=True)
    tool_guard.install(ToolGuard(denied=frozenset({"send_email"})))
    call, staged = _executor(world)
    assert (await call("send_email", EMAIL))[1] is False
    assert staged == [("send_email", EMAIL)]


async def test_the_switch_is_read_at_each_proposal(world):
    call, staged = _executor(world)
    _switch(world.settings)
    assert (await call("send_email", EMAIL))[1] is False
    _switch(world.settings, sends=True)
    assert (await call("send_email", EMAIL))[1] is True
    world.settings._owner_addresses = ()
    assert (await call("send_email", EMAIL))[1] is False
    assert len(staged) == 2


# ---- proven requests -------------------------------------------------------------------------------------------

# Four shapes of a schedule that cannot run, and what each is told.
BAD_SCHEDULES = [
    ({"task": "t", "cron_expr": "30 12 * * *"}, "unknown argument 'cron_expr'"),
    ({"task": "t", "every": "daily at 12:30 and 18:00"}, "Cannot parse recurring schedule"),
    ({"task": "t", "fire_at": "2031-01-01T00:00:00Z", "schedule_type": "once"}, "unknown argument 'fire_at'"),
    ({"task": "t", "when": "in 2 hours", "timeout_seconds": 900}, "unknown argument 'timeout_seconds'"),
]


@pytest.mark.parametrize("sends", [False, True])
@pytest.mark.parametrize(("arguments", "needle"), BAD_SCHEDULES)
async def test_a_schedule_that_cannot_run_goes_back_to_the_model(world, arguments, needle, sends):
    _switch(world.settings, sends=sends, checks=True)
    call, staged = _executor(world)
    text, is_error = await call("schedule_task", arguments)
    assert is_error and needle in text and staged == []
    _switch(world.settings, sends=sends)
    assert (await call("schedule_task", arguments))[1] is False  # off: staged as before
    assert staged == [("schedule_task", arguments)]


@combinations
async def test_each_switch_decides_its_own_part_and_nothing_of_the_other(world, sends, checks):
    _switch(world.settings, sends=sends, checks=checks)
    call, staged = _executor(world)
    missing = str(world.workspace / "nothing.txt")
    own, _ = await call("send_email", EMAIL)
    assert ("call it yourself" in own) is sends
    unknown, _ = await call("send_email", {**OTHER, "x": 1})
    assert ("unknown argument 'x'" in unknown) is checks
    gone, _ = await call("send_file", {"file_path": missing})
    assert (f"File not found: {missing}" in gone) is checks
    schedule, _ = await call("schedule_task", SCHEDULE)
    assert (LINE in schedule) is checks
    expected = [] if sends else [("send_email", EMAIL)]
    if not checks:
        expected += [("send_email", {**OTHER, "x": 1}), ("send_file", {"file_path": missing})]
    assert staged == [*expected, ("schedule_task", SCHEDULE)]


@combinations
async def test_with_both_off_every_reply_is_as_it_was_and_a_part_that_is_off_replies_as_with_both_off(
    world, sends, checks
):
    """Byte for byte, the short id aside: the reply to a call that neither switch that is on concerns."""

    async def replies():
        call, _staged = _executor(world)
        out = {}
        for name, (tool, arguments) in {
            "own": ("send_email", EMAIL),
            "other": ("send_email", OTHER),
            "unknown": ("send_email", {**OTHER, "x": 1}),
            "missing": ("send_email", {"to": "kim@example.com"}),
            "schedule": ("schedule_task", SCHEDULE),
            "bash": ("bash", {"command": "git push"}),
        }.items():
            text, is_error = await call(tool, arguments)
            out[name] = (re.sub(r"proposal [0-9a-f]{8}", "proposal <id>", text), is_error)
        return out

    _switch(world.settings)
    both_off = await replies()
    reply = "It reaches the owner only when you end this turn with resolve_intention(decision='ask'), and it runs only "
    reply += "if the owner approves it."
    assert both_off["schedule"] == (f"Staged proposal <id> (schedule_task). {reply}", False)
    assert both_off["own"] == (f"Staged proposal <id> (send_email). {reply}", False)
    _switch(world.settings, sends=sends, checks=checks)
    changed = {name for name, value in (await replies()).items() if value != both_off[name]}
    assert changed == ({"own"} if sends else set()) | ({"unknown", "schedule"} if checks else set())


@pytest.mark.parametrize("key", ["reasons", "Reason", "REASON", " reason", "reason ", "rationale", "why", "note"])
def test_the_exemption_is_for_the_one_key_reason(world, key):
    validate = world.dispatcher.validate_call
    for tool, arguments in (("bash", {"command": "ls"}), ("send_email", OTHER), ("schedule_task", SCHEDULE)):
        assert validate(tool, {**arguments, "reason": "why"}, proven=True) == []
        [problem] = validate(tool, {**arguments, key: "why"}, proven=True)
        assert problem.startswith(f"unknown argument '{key}'")
        [problem] = validate(tool, {**arguments, "reason": "why", key: "why"}, proven=True)
        assert problem.startswith(f"unknown argument '{key}'")


@pytest.mark.parametrize(
    ("arguments", "problem"),
    [
        ({"task": "t"}, "Exactly one of 'when' or 'every' must be provided."),
        (
            {"task": "t", "when": "in 2 hours", "every": "30 minutes"},
            "Exactly one of 'when' or 'every' must be provided.",
        ),
        (
            {"task": "t", "when": "2001-01-01T00:00:00Z"},
            "Schedule error: Time is in the past: 2001-01-01T00:00:00+00:00",
        ),
        ({"task": "t", "when": "no time at all"}, "Schedule error: Cannot parse time: 'no time at all'"),
        ({"task": "t", "when": "in 99999999999 days"}, "Schedule error: OverflowError"),
        ({"task": "t", "when": 7}, "Schedule error: AttributeError"),
        ({"task": "t", "when": "in 2 hours"}, None),
        ({"task": "t", "when": "", "every": "30 minutes"}, None),
        ({"task": "t", "every": "every monday at 10am"}, None),
        ({"task": "t", "every": "daily at 12:30"}, None),
        ({"task": "t", "every": "0 8 * * 1-5 Asia/Kolkata"}, None),
    ],
)
def test_the_schedule_dry_check(arguments, problem):
    assert schedule_problem(arguments) == problem


async def test_the_dry_check_refuses_what_the_handler_refuses(world):
    """The check and the handler read the same arguments the same way."""
    for arguments, _needle in BAD_SCHEDULES[1:2]:
        text, is_error = await world.dispatcher.dispatch("schedule_task", dict(arguments))
        assert is_error and schedule_problem(arguments) in text


def test_a_file_that_is_not_there_or_is_too_large_is_a_problem(world, monkeypatch):
    validate = world.dispatcher.validate_call
    missing = str(world.workspace / "nothing.txt")
    assert validate("send_file", {"file_path": missing}, proven=True) == [f"File not found: {missing}"]
    assert validate("send_file", {"file_path": str(world.workspace)}, proven=True) != []
    assert validate("send_file", {"file_path": world.report}, proven=True) == []
    assert validate("send_email", {**OTHER, "attachments": missing}, proven=True) == [f"attachment not found: {missing}"]
    monkeypatch.setattr(telegram_tools, "_MAX_FILE_SIZE", 0)
    [problem] = validate("send_file", {"file_path": world.report}, proven=True)
    assert problem.startswith("File too large")
    (world.workspace / "big.bin").write_bytes(b"0" * (1024 * 1024 + 1))
    [problem] = validate("send_email", {**OTHER, "attachments": [str(world.workspace / "big.bin")]}, proven=True)
    assert "1MB total limit" in problem
    for arguments in (OTHER, {**OTHER, "attachments": [world.report]}, {**OTHER, "attachments": None}):
        assert validate("send_email", arguments, proven=True) == []
    # Off: none of these is read.
    assert validate("send_file", {"file_path": missing}) == []
    assert validate("send_email", {**OTHER, "attachments": missing}) == []


@pytest.mark.parametrize("attachments", [5, True, 2.5, {"a": 1}, [["a"]]])
async def test_a_check_that_fails_is_a_problem_the_model_reads(world, attachments):
    _switch(world.settings, checks=True)
    call, staged = _executor(world)
    text, is_error = await call("send_email", {**OTHER, "attachments": attachments})
    assert is_error and text.startswith("Error: this call is not well-formed: ") and staged == []
    _switch(world.settings)
    assert (await call("send_email", {**OTHER, "attachments": attachments}))[1] is False  # off: staged as before


def test_a_failed_check_names_the_kind_of_error_and_never_its_text():
    def check(args):
        raise ValueError(f"no {args['path']}")

    async def touch(path: str):
        return {"content": [{"type": "text", "text": "ok"}]}

    dispatcher = ToolDispatcher()
    dispatcher.register("touch", touch, {"type": "object", "properties": {"path": {}}}, dry_check=check)
    assert dispatcher.validate_call("touch", {"path": "a"}, proven=True) == [
        "its arguments could not be checked (ValueError)"
    ]
    assert dispatcher.validate_call("touch", {"path": "a"}) == []


def test_an_unknown_argument_is_a_problem_and_a_reason_is_not(world):
    validate = world.dispatcher.validate_call
    [problem] = validate("bash", {"command": "ls", "cmd": "ls"}, proven=True)
    assert problem.startswith("unknown argument 'cmd' (bash takes command, keys, timeout")
    assert "_" not in problem.split("takes")[1]  # no argument the dispatcher sets itself
    assert validate("bash", {"command": "ls", "reason": "why", "timeout": 5}, proven=True) == []
    assert validate("send_email", {**OTHER, "reason": "why"}, proven=True) == []
    # A parameter of the handler that the schema does not declare runs today, so it is accepted.
    assert validate("schedule_task", {**SCHEDULE, "intent": "look", "wake_policy": "report"}, proven=True) == []
    assert validate("send_email", {**OTHER, "bcc": "kim@example.com"}, proven=True) != []
    assert validate("bash", {"command": "ls", "cmd": "ls"}) == []  # off: as before


async def test_bash_runs_a_call_with_a_reason(world):
    """Why ``reason`` is accepted: the dispatcher takes it out of every call whose schema does not declare it."""
    seen = {}

    async def bash(command: str, timeout: int | None = None, **hidden):
        seen.update(hidden, command=command)
        return {"content": [{"type": "text", "text": "ok"}]}

    dispatcher = ToolDispatcher()
    dispatcher.register("bash", bash, {"type": "object", "properties": {"command": {"type": "string"}}})
    assert await dispatcher.dispatch("bash", {"command": "ls", "reason": "why"}) == ("ok", False)
    assert seen["command"] == "ls" and "reason" not in seen


def test_a_handler_that_takes_any_name_and_an_mcp_tool_are_judged_by_their_schema_alone():
    async def anything(**kwargs):
        return {"content": [{"type": "text", "text": "ok"}]}

    async def named(path: str, _session_id: str | None = None):
        return {"content": [{"type": "text", "text": "ok"}]}

    dispatcher = ToolDispatcher()
    dispatcher.register("variadic", anything, {"type": "object", "properties": {"a": {}}})
    dispatcher.register("mcp__notes__search", anything, {"type": "object"})
    dispatcher.register("named", named, {"type": "object"})
    assert dispatcher.validate_call("variadic", {"b": 1}, proven=True) == []
    assert dispatcher.validate_call("mcp__notes__search", {"b": 1}, proven=True) == []
    assert dispatcher.validate_call("named", {"path": "a"}, proven=True) == []
    assert dispatcher.validate_call("named", {"path": "a", "b": 1}, proven=True) == [
        "unknown argument 'b' (named takes path)"
    ]
    dispatcher.register("declared", named, {"type": "object", "properties": {"b": {}}})
    assert dispatcher.validate_call("declared", {"path": "a", "b": 1}, proven=True) == []  # the schema declares it
    assert "reserved" in dispatcher.validate_call("named", {"path": "a", "_session_id": "x"}, proven=True)[0]


def test_a_dry_check_is_asked_only_for_a_call_that_is_otherwise_well_formed_and_goes_with_its_tool():
    asked = []

    def check(args):
        asked.append(args)
        return "not now"

    async def touch(path: str):
        return {"content": [{"type": "text", "text": "ok"}]}

    schema = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
    dispatcher = ToolDispatcher()
    dispatcher.register("touch", touch, schema, dry_check=check)
    assert dispatcher.validate_call("touch", {}, proven=True) == ["missing required argument 'path'"]
    assert asked == []
    assert dispatcher.validate_call("touch", {"path": "a"}, proven=True) == ["not now"]
    dispatcher.register("touch", touch, schema)
    assert dispatcher.validate_call("touch", {"path": "a"}, proven=True) == []
    dispatcher.register("touch", touch, schema, dry_check=check)
    dispatcher.unregister("touch")
    dispatcher.register("touch", touch, schema)
    assert dispatcher.validate_call("touch", {"path": "a"}, proven=True) == []


# ---- the line of a schedule --------------------------------------------------------------------------------------


async def test_the_reply_to_a_staged_schedule_says_what_its_runs_may_do(world):
    call, _staged = _executor(world)
    _switch(world.settings, sends=True)
    off, _ = await call("schedule_task", SCHEDULE)
    assert LINE not in off
    _switch(world.settings, checks=True)
    on, is_error = await call("schedule_task", SCHEDULE)
    assert not is_error and on.endswith(f"only if the owner approves it. {LINE}")
    other, _ = await call("send_email", OTHER)
    assert LINE not in other


def test_the_line_is_a_schedules_and_only_with_the_switch(world):
    _switch(world.settings, sends=True)
    assert continuation.proposal_line("schedule_task", world.settings) is None
    _switch(world.settings, checks=True)
    assert continuation.proposal_line("schedule_task", world.settings) == LINE
    assert continuation.proposal_line("send_email", world.settings) is None
    assert continuation.proposal_line("schedule_task", None) is None


def _row():
    return SimpleNamespace(
        id=uuid.UUID(int=1),
        tool="schedule_task",
        rationale="Look daily.",
        arguments=SCHEDULE,
        deadline=datetime(2031, 1, 1, tzinfo=UTC),
    )


def test_the_line_stands_under_the_call_on_every_surface():
    for rendered, line in (
        (render_proposal_html(_row(), "n", LINE), LINE),
        (continuation.proposal_text(_row(), "n", LINE), LINE),
    ):
        lines = rendered.split("\n")
        assert lines.count(line) == 1
        assert lines.index(line) < next(i for i, text in enumerate(lines) if "Nous says" in text)
    assert render_proposal_html(_row(), "n", "a<b").count("a&lt;b") == 1
    card = _proposal(line=LINE)
    assert str(card).count(LINE) == 1
    shown = card.components[0]["children"]
    assert shown.index("line") == shown.index("call") + 1
    assert _proposal().components[0]["children"] == [child for child in shown if child != "line"]
    for plain in (render_proposal_html(_row(), "n"), continuation.proposal_text(_row(), "n"), str(_proposal())):
        assert LINE not in plain


@pytest.mark.postgres_only
async def test_a_published_schedule_carries_the_line_and_with_the_switch_off_does_not(env_factory):  # noqa: F811
    for on in (True, False):
        env = await _env(env_factory)
        _switch(env.settings, sends=not on, checks=on)
        _root, got = await claimed(env)
        await stage(env, got, tool="schedule_task", arguments={**SCHEDULE, "task": "z" * 1800}, rationale="r" * 1000)
        await commit_ask(env, got, note="n" * 4000)
        [body] = [row.body for row in await inbox_rows(env) if row.msg_type == continuation.MSG_PROPOSAL]
        http = _http()
        assert await _publisher(env, http).push_due(now=_later()) == 1
        text = _payload(http)["text"]
        assert (LINE in body) is on and (LINE in text) is on
        row = next(row for row in await inbox_rows(env) if row.msg_type == continuation.MSG_PROPOSAL)
        proposal = await proposal_row(env, row.source_id)
        built, _key, _alert = await _publisher(env, http)._card_for(row, proposal, None, datetime.now(UTC))
        assert (LINE in str(built.components)) is on
        async with env.db.session() as s:
            waiting = await continuation.awaiting_items(s, env.agent, [str(proposal.id)], [], settings=env.settings)
        [item] = waiting["proposals"]
        shown = {"id", "short_id", "tool", "arguments", "why", "expires_at"}
        assert set(item) == shown | ({"line"} if on else set())
        assert item.get("line") == (LINE if on else None)
        assert _plain_length(text) < 4096


# ---- a real decision turn ----------------------------------------------------------------------------------------


@pytest.mark.postgres_only
@combinations
async def test_a_real_decision_turn_is_told_mails_the_owner_itself_and_proposes_the_rest(
    runner_env,  # noqa: F811
    sends,
    checks,
):
    def propose(tool, arguments):
        return use("propose_action", tool=tool, arguments=arguments, rationale="The owner wants it.")

    env = await runner_env(
        [propose("send_email", EMAIL)],
        [use("send_email", **EMAIL)],
        [propose("send_email", {**OTHER, "x": 1})],
        [_ask()],
        email_user="nous@example.com",
    )
    sent: list[dict] = []

    async def send_email(to, subject, body):
        sent.append({"to": to, "subject": subject, "body": body})
        return {"content": [{"type": "text", "text": "sent"}]}

    env.dispatcher.register("send_email", send_email, SEND_EMAIL_SCHEMA)
    _switch(env.settings, sends=sends, checks=checks)
    root = await make_root(env)
    await record(env, root)
    await _cont(env).run_arrival(root.id)
    first = env.model.calls[0]
    assert ("send_email" in {tool["name"] for tool in first["tools"]}) is sends
    assert ("One exception: you may send to the owner alone with send_email" in str(first["messages"])) is sends
    assert sent == ([EMAIL] if sends else [])
    async with env.db.session() as s:
        mine = select(IntentionProposal).where(IntentionProposal.agent_id == env.agent)
        rows = (await s.execute(mine.order_by(IntentionProposal.created_at))).scalars().all()
    staged = ([] if sends else [EMAIL]) + ([] if checks else [{**OTHER, "x": 1}])
    assert [row.arguments for row in rows] == staged
    told = str(env.model.calls[-1]["messages"])
    assert ("goes only to the owner" in told) is sends and ("unknown argument 'x'" in told) is checks


# ---- the approved call -------------------------------------------------------------------------------------------


@pytest.mark.postgres_only
@pytest.mark.parametrize("on", [True, False])
async def test_an_approved_call_is_checked_again_before_it_runs(env_factory, on):  # noqa: F811
    """With the switch on, a stored call that could not run is failed and not dispatched; off, it is dispatched."""
    from nous.handlers.continuation_runner import ContinuationRunner

    env = await env_factory(**CONT)
    _switch(env.settings, sends=not on, checks=on)
    _root, got = await claimed(env)
    proposal_id = await stage(env, got, tool="touch", arguments={"path": "a", "mode": "x"})
    await commit_ask(env, got)
    async with env.db.session() as s:
        row = await s.get(IntentionProposal, proposal_id)
        row.state = "approved"
        row.decided_at = datetime.now(UTC)
        row.deadline = datetime.now(UTC) + timedelta(hours=1)
        await s.commit()

    async def touch(path: str):
        return {"content": [{"type": "text", "text": "ok"}]}

    dispatcher = ToolDispatcher()
    dispatcher.register("touch", touch, {"type": "object", "properties": {"path": {"type": "string"}}})
    runner = MagicMock()
    runner.execute_single_call = AsyncMock(return_value=SimpleNamespace(text="ok", is_error=False, send_key=None))
    work = ContinuationRunner.__new__(ContinuationRunner)
    work._db, work._settings, work._agent_id = env.db, env.settings, env.agent
    work._dispatcher, work._runner, work._bus = dispatcher, runner, None
    work._emit_decided = AsyncMock()
    work.wake = MagicMock()
    await work.execute_approved_proposal(proposal_id)
    stored = await proposal_row(env, proposal_id)
    if on:
        assert runner.execute_single_call.await_count == 0
        assert stored.state == "failed" and "unknown argument 'mode'" in stored.error and "NOT run" in stored.error
    else:
        assert runner.execute_single_call.await_count == 1 and stored.state == "executed"
