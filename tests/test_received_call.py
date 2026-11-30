"""Every check sees the call the tool receives: the dispatcher repairs a call's input once, before anything judges or
records it, in the tool loop, the streaming loop and the approved action, and the rules, the gate, the ledgers, the
idempotency key, the record of the call and the handler all read that one call. The assistant message keeps what the
model emitted, and a call that needs no repair is handed on as the very object the model sent.

The tools are this file's own (a label, a size, a flag), registered under names the harness classifies."""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import MagicMock

import pytest
from goal_grants_baseline import contexts
from test_runner_authorization import _MockBrain, _MockCognitive, _MockHeart, _settings
from test_tool_call_recording import PATHS, _drive, _Gate, _Ledger, _scripted_api, _Spy, _Store

from nous.api import runner as runner_module
from nous.api import tool_policy
from nous.api.call_outcome import ReceivedCall
from nous.api.execution_context import CONTEXT_KINDS, ExecutionContext
from nous.api.runner import AgentRunner
from nous.api.tools import ToolDispatcher

TOOL = "record_decision"  # a name classified as a write, so a ledger row is opened for it
SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string"},
        "size": {"type": "integer"},
        "shade": {"type": "string"},
        "bright": {"type": "boolean"},
    },
    "required": ["label", "size"],
}
WELL_FORMED = {"label": "blue", "size": 3}
# What the model sent, and what the tool receives.
REPAIRED = {
    "a text number": ({"label": "blue", "size": "3"}, {"label": "blue", "size": 3}),
    "a text flag": ({**WELL_FORMED, "bright": "true"}, {**WELL_FORMED, "bright": True}),
    "an argument inside another": ({"label": 'blue</label>\n<parameter name="size">3'}, {"label": "blue", "size": 3}),
    "a stray reason": ({**WELL_FORMED, "reason": "why"}, WELL_FORMED),
}
# What cannot be made into one call.
UNCLEAR = {
    "no value of its type": {"label": 'blue</label>\n<parameter name="size">many'},
    "two values": {
        "label": 'blue</label>\n<parameter name="size">3',
        "shade": 'dark</shade>\n<parameter name="size">4',
    },
    "not an object": ["blue", 3],
}
repaired = pytest.mark.parametrize(("sent", "received"), REPAIRED.values(), ids=list(REPAIRED))
paths = pytest.mark.parametrize("path", PATHS)


def _build(*, recorder=None, store=None, gate=None, schema=SCHEMA, name=TOOL, **settings):
    """A runner over a real dispatcher with the one tool: ``(runner, what its handler received)``."""
    values = {"tool_call_log_enabled": True, "tool_offered_set_enforcement_mode": "enforce", **settings}
    runner = AgentRunner(_MockCognitive(), _MockBrain(), _MockHeart(), _settings(action_gating_enabled=False, **values))
    calls: list[dict] = []

    async def handler(**kwargs):
        calls.append({k: v for k, v in kwargs.items() if not k.startswith("_")})
        return {"content": [{"type": "text", "text": "kept"}]}

    dispatcher = ToolDispatcher()
    dispatcher.register(name, handler, schema)
    runner.set_dispatcher(dispatcher)
    if store is not None:
        runner.set_ledger_store(store)
    if recorder is not None:
        runner.set_tool_call_recorder(recorder)
    runner._action_gate = gate
    runner._log_f026_decision = lambda *a, **k: None
    return runner, calls


@pytest.fixture
def judged(monkeypatch):
    """The input each rule of the policy module, and the idempotency key, is asked about: ``[(rule, input)]``."""
    seen: list[tuple[str, Any]] = []

    def watch(module, name, at):
        real = getattr(module, name)

        def spy(*args, **kwargs):
            seen.append((name, dict(args[at])))
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, spy)

    watch(tool_policy, "internal_only_call_violation", 2)
    watch(tool_policy, "heartbeat_outward_violation", 1)
    watch(tool_policy, "heartbeat_spawn_violation", 1)
    watch(tool_policy, "undoable_violation", 2)
    watch(tool_policy, "evaluate", 2)
    watch(runner_module, "idempotency_key", 2)
    return seen


def _sent_back(runner: AgentRunner, path: str, scripted) -> list:
    """The messages of the turn's second model call."""
    return scripted[1] if path == "run_turn" else runner._call_api_stream.call_args_list[1][0][1]


async def _turn(runner, path, sent) -> list:
    """One whole turn whose model makes the one call; the messages of its second model call."""
    script: list = []
    rounds = [[("t1", TOOL, sent)]]
    if path == "run_turn":
        runner._call_api, script = _scripted_api(rounds)
        try:
            await runner.run_turn("s1", "go")
        finally:
            runner._api_shared = True
            await runner.close()
    else:
        await _drive(runner, path, rounds)
    return _sent_back(runner, path, script)


def _blocks(messages, kind) -> list[dict]:
    return [
        block
        for message in messages
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == kind
    ]


def _loop_context(kind: str, **extra) -> ExecutionContext:
    if kind == "continuation" or extra.get("authority") == "internal_only":
        root = uuid.uuid4()
        extra = {"authority": "internal_only", "intention_id": root, "root_intention_id": root, **extra}
    return ExecutionContext(kind=kind, session_id="s1", **extra)


async def _loop(runner, sent, ctx, name=TOOL, **over):
    """One tool loop of ``ctx`` whose model makes the one call: ``(results, messages of the second model call)``."""
    from nous.api.models import Conversation, Message

    runner._call_api, script = _scripted_api([[("t1", name, sent)]])
    conversation = Conversation(session_id="s1")
    conversation.messages.append(Message(role="user", content="go"))
    _text, results, _usage, _thinking = await runner._tool_loop(
        "system",
        conversation,
        "task",
        session_id="s1",
        is_subtask=ctx.kind in ("subtask", "dag_node"),
        context=ctx,
        is_background=ctx.is_background,
        **over,
    )
    return results, script[1]


# ---- one call for every check --------------------------------------------------------------------------------------


@paths
@repaired
async def test_every_check_and_record_of_a_turn_sees_the_call_the_tool_receives(path, sent, received, judged):
    recorder, store, gate = _Spy(), _Store(), _Gate()
    runner, calls = _build(recorder=recorder, store=store, gate=gate, outside_content_tagging_mode="shadow")
    runner._ledgers["s1"] = ledger = _Ledger("s1")
    noted: list = []
    runner._cognitive.note_tool_dispatch = lambda session_id, name, tool_input: noted.append(dict(tool_input))
    messages = await _turn(runner, path, dict(sent))
    assert calls == [received]  # the handler
    assert judged and all(tool_input == received for _rule, tool_input in judged)  # the rules, the idempotency key
    assert gate.inputs == [(TOOL, received)]  # the action gate
    assert store.inputs == [(TOOL, received)]  # the durable ledger
    assert ledger.inputs == [(TOOL, received)]  # the turn's own ledger
    assert noted == [received]  # what the session is told it dispatched
    (rec,) = recorder.records
    assert rec.outcome == "ran" and json.loads(rec.input_text) == received  # the record of the call
    (block,) = _blocks(messages, "tool_use")
    assert block["input"] == sent  # the model reads back what it emitted


@pytest.mark.parametrize("kind", sorted(set(CONTEXT_KINDS) - {"approved_action"}))
@repaired
async def test_every_rule_of_every_kind_of_turn_sees_the_call_the_tool_receives(kind, sent, received, judged):
    for extra in ({}, {"authority": "internal_only"}, {"undoable": True}):
        if kind == "continuation" and extra.get("undoable"):
            continue
        judged.clear()
        runner, calls = _build(store=_Store(), tool_context_policy_mode="enforce")
        results, _messages = await _loop(runner, dict(sent), _loop_context(kind, **extra))
        assert judged and all(tool_input == received for _rule, tool_input in judged), (kind, extra)
        assert [result.arguments for result in results] == [received]
        assert calls in ([received], [])  # a kind that may not write is refused, having judged the same call
        named = {rule for rule, _tool_input in judged}
        internal = kind == "continuation" or extra.get("authority") == "internal_only"
        assert ("internal_only_call_violation" in named) is internal
        assert ("heartbeat_outward_violation" in named) is (kind == "heartbeat_triage")


@repaired
async def test_a_refused_call_is_recorded_as_the_call_that_was_judged(sent, received):
    recorder, store = _Spy(), _Store()
    runner, calls = _build(recorder=recorder, store=store)
    results, _messages = await _loop(runner, dict(sent), _loop_context("subtask"), tool_filter=["other"])
    assert calls == []
    (rec,) = recorder.records
    assert rec.outcome == "refused" and json.loads(rec.input_text) == received
    assert results[0].arguments == received


@paths
@repaired
async def test_a_gated_call_is_recorded_as_the_call_that_was_judged(path, sent, received):
    recorder, gate = _Spy(), _Gate(block=frozenset({TOOL}))
    runner, calls = _build(recorder=recorder, store=_Store(), gate=gate, action_gating_mode="enforce")
    runner._ledgers["s1"] = ledger = _Ledger("s1")
    await _turn(runner, path, dict(sent))
    assert calls == [] and gate.inputs == [(TOOL, received)] == ledger.inputs
    (rec,) = recorder.records
    assert rec.outcome == "gated" and json.loads(rec.input_text) == received


@repaired
async def test_an_approved_call_is_judged_recorded_and_run_as_the_tool_receives_it(sent, received, judged):
    recorder, store = _Spy(), _Store()
    runner, calls = _build(recorder=recorder, store=store)
    out = await _approved(runner, dict(sent))
    assert not out.is_error and calls == [received] and store.inputs == [(TOOL, received)]
    assert judged and all(tool_input == received for _rule, tool_input in judged)
    (rec,) = recorder.records
    assert json.loads(rec.input_text) == received


async def _approved(runner, sent):
    ctx = ExecutionContext(
        kind="approved_action", session_id="proposal-1", proposal_id=uuid.uuid4(), declared_tools=(TOOL,)
    )
    return await runner.execute_single_call(ctx, TOOL, sent)


@pytest.mark.parametrize("path", [*PATHS, "approved"])
async def test_the_repair_is_made_once(path, monkeypatch):
    runner, calls = _build(store=_Store(), gate=_Gate())
    repairs: list = []
    real = ToolDispatcher._repair
    monkeypatch.setattr(
        ToolDispatcher, "_repair", lambda self, name, args: repairs.append(name) or real(self, name, args)
    )
    sent, received = REPAIRED["an argument inside another"]
    await (_approved(runner, dict(sent)) if path == "approved" else _turn(runner, path, dict(sent)))
    assert repairs == [TOOL] and calls == [received]


@pytest.mark.parametrize("path", [*PATHS, "approved"])
async def test_the_dispatch_is_told_of_a_repair_only_when_there_was_one(path):
    for sent, told in ((REPAIRED["a text number"][0], True), (WELL_FORMED, False)):
        runner, calls = _build()
        asked: list = []
        real = runner._dispatcher.dispatch

        async def spy(name, args, _asked=asked, _real=real, **kwargs):
            _asked.append("received" in kwargs)
            return await _real(name, args, **kwargs)

        runner._dispatcher.dispatch = spy
        await (_approved(runner, dict(sent)) if path == "approved" else _turn(runner, path, dict(sent)))
        assert asked == [told] and calls == [WELL_FORMED]


@paths
async def test_the_model_is_still_told_what_was_recovered(path):
    """The result's first words are the dispatcher's own, as before; a conversion is not mentioned, as before."""
    for name, told in (("an argument inside another", True), ("a text number", False)):
        runner, _calls = _build()
        messages = await _turn(runner, path, dict(REPAIRED[name][0]))
        (result,) = _blocks(messages, "tool_result")
        assert str(result["content"]).startswith("[input repaired] size had to be recovered") is told
        assert "kept" in str(result["content"])


async def test_what_the_runner_adds_after_the_repair_reaches_the_tool():
    sent, received = REPAIRED["an argument inside another"]
    schema = {**SCHEMA, "properties": {**SCHEMA["properties"], "source_episode_id": {"type": "string"}}}
    runner, calls = _build(schema=schema, name="learn_fact")
    runner._cognitive.get_active_episode_id = lambda session_id: "e-1"
    await _loop(runner, dict(sent), _loop_context("subtask"), name="learn_fact")
    assert calls == [{**received, "source_episode_id": "e-1"}]


# ---- what cannot be made into one call -----------------------------------------------------------------------------


@paths
@pytest.mark.parametrize("sent", UNCLEAR.values(), ids=list(UNCLEAR))
async def test_a_call_that_cannot_be_made_into_one_is_answered_before_it_is_judged(path, sent, judged):
    recorder, store, gate = _Spy(), _Store(), _Gate()
    runner, calls = _build(recorder=recorder, store=store, gate=gate)
    asked: list = []
    runner._authorize_checks = lambda *a, **k: asked.append(a)
    messages = await _turn(runner, path, sent)
    assert (calls, judged, asked, gate.inputs, store.inputs, store.events) == ([], [], [], [], [], [])
    (result,) = _blocks(messages, "tool_result")
    assert result["is_error"] is True
    if isinstance(sent, dict):  # the dispatcher's own words
        assert (result["content"], True) == await runner._dispatcher.dispatch(TOOL, sent)
    else:
        assert result["content"] == f"Tool error: {TOOL} needs its input as a JSON object."
    (block,) = _blocks(messages, "tool_use")
    assert block["input"] == sent
    (rec,) = recorder.records
    assert rec.outcome == "bad_input" and rec.is_error and rec.ledger_entry_id is None


async def test_an_approved_call_that_cannot_be_made_into_one_is_answered_before_it_is_judged(judged):
    for sent in UNCLEAR.values():
        recorder, store = _Spy(), _Store()
        runner, calls = _build(recorder=recorder, store=store)
        out = await _approved(runner, sent)
        assert out.is_error and calls == [] and judged == [] and store.events == []
        assert recorder.records[0].outcome == "bad_input"


async def test_a_repair_that_fails_is_an_answer_and_never_raises(monkeypatch, judged):
    def broken(self, name, args):
        raise RuntimeError("no")

    monkeypatch.setattr(ToolDispatcher, "_repair", broken)
    runner, calls = _build()
    results, _messages = await _loop(runner, dict(WELL_FORMED), _loop_context("subtask"))
    assert calls == [] and judged == [] and results[0].error == "Tool error: no"


async def test_the_same_value_twice_is_one_value_and_two_leave_the_argument_missing():
    runner, _calls = _build()
    twice = {"label": 'blue</label>\n<parameter name="size">3', "shade": 'dark</shade>\n<parameter name="size">3'}
    got = runner._dispatcher.receive(TOOL, twice)
    assert got.args == {"label": "blue", "size": 3, "shade": twice["shade"]}  # cut from where it was read
    assert got.refusal is None and got.recovered == ("size",)
    unclear = runner._dispatcher.receive(TOOL, UNCLEAR["two values"])
    assert unclear.missing == ("size",) and unclear.args == UNCLEAR["two values"] and unclear.refusal is not None


@paths
async def test_a_call_that_only_lacks_an_argument_is_judged_first_as_before(path, judged):
    """Nothing to recover: the dispatcher says what is missing, after the checks, and its ledger row is closed."""
    store = _Store()
    runner, calls = _build(store=store, gate=_Gate())
    messages = await _turn(runner, path, {"label": "blue"})
    assert calls == [] and judged and store.inputs == [(TOOL, {"label": "blue"})]
    (result,) = _blocks(messages, "tool_result")
    assert result["content"].startswith(f"Tool error: {TOOL} is missing required argument(s): size.")


def test_with_the_recovery_off_nothing_is_recovered_and_nothing_is_unclear():
    dispatcher = ToolDispatcher(arg_salvage_enabled=False)
    dispatcher.register(TOOL, MagicMock(), SCHEMA)
    for sent in (REPAIRED["an argument inside another"][0], UNCLEAR["two values"]):
        got = dispatcher.receive(TOOL, sent)
        assert got.args is sent and got.refusal is None and not got.changed


# ---- a call that needs no repair ------------------------------------------------------------------------------------


@pytest.mark.parametrize("schema", [SCHEMA, {"type": "object"}, {}], ids=["declared", "no properties", "no schema"])
def test_a_call_that_needs_no_repair_is_the_object_the_model_sent(schema):
    dispatcher = ToolDispatcher()
    dispatcher.register(TOOL, MagicMock(), schema)
    sent = dict(WELL_FORMED)
    got = dispatcher.receive(TOOL, sent)
    assert got.args is sent and got == ReceivedCall(sent)


def test_a_name_that_is_not_registered_is_left_as_it_is():
    dispatcher = ToolDispatcher()
    for sent in ({"reason": "why"}, ["x"], None, "x"):
        got = dispatcher.receive("not_a_tool", sent)
        assert got.args is sent and got.refusal is None and not got.changed


async def test_a_dispatcher_without_the_repair_receives_the_input_as_it_is():
    runner, _calls = _build()
    sent = dict(WELL_FORMED)
    for dispatcher in (object(), MagicMock()):
        runner._dispatcher = dispatcher
        assert runner._receive(TOOL, sent).args is sent


def _context_ids():
    return [(key, ctx) for key, ctx in contexts(TOOL) if ctx.kind != "approved_action"]


@pytest.mark.parametrize(("key", "ctx"), _context_ids(), ids=[key for key, _ctx in _context_ids()])
@pytest.mark.parametrize("sent", [WELL_FORMED, {**WELL_FORMED, "shade": "dark", "bright": True}], ids=["least", "all"])
async def test_a_well_formed_call_is_judged_and_dispatched_as_before_in_every_kind_of_turn(key, ctx, sent, monkeypatch):
    """The same turn twice, the second over a dispatcher that repairs nothing before the checks (as before): the same
    inputs judged, the same words back to the model, the same records, and the same dispatch, argument for argument."""

    async def run(*, before: bool):
        recorder, store = _Spy(), _Store()
        runner, calls = _build(recorder=recorder, store=store, gate=_Gate(), tool_context_policy_mode="enforce")
        if before:
            runner._receive = lambda name, tool_input: ReceivedCall(tool_input)
        dispatched: list = []
        real = runner._dispatcher.dispatch

        async def spy(name, args, **kwargs):
            dispatched.append((name, dict(args), sorted(kwargs)))
            return await real(name, args, **kwargs)

        runner._dispatcher.dispatch = spy
        authorized: list = []
        checks = runner._authorize_checks

        def judge(turn, name, offered, session_id, tool_input, **kwargs):
            refusal = checks(turn, name, offered, session_id, tool_input, **kwargs)
            authorized.append((name, dict(tool_input), refusal))
            return refusal

        runner._authorize_checks = judge
        results, messages = await _loop(runner, dict(sent), ctx)
        return (
            calls,
            dispatched,
            authorized,
            store.inputs,
            [(result.arguments, result.error, result.result) for result in results],
            [(rec.outcome, rec.input_text, rec.error_text, rec.result_preview) for rec in recorder.records],
            json.dumps(messages, sort_keys=True, default=str),
        )

    now = await run(before=False)
    assert now == await run(before=True)
    assert now[2] and all("received" not in kwargs for _name, _args, kwargs in now[1])


# ---- the rules that read a value the repair changes -----------------------------------------------------------------


async def test_a_flag_sent_as_text_is_judged_as_the_tool_receives_it(tmp_path):
    """send_file's own rule, in a whole loop, under the owner's switch and under a goal's grant."""
    from nous.api.telegram_tools import _SEND_FILE_SCHEMA
    from nous.autonomy import tool_guard

    saved = tool_guard.current()
    tool_guard.install(None)
    try:
        for owner_sends in (True, False):
            for flag, sends in (("false", True), ("true", False)):
                workspace = (tmp_path / f"ws-{owner_sends}-{flag}").resolve()
                runner, _calls = _build(workspace_dir=str(workspace))
                ctx = _loop_context("subtask", authority="internal_only")
                folder = workspace / "intentions" / str(ctx.root_intention_id)
                folder.mkdir(parents=True)
                (folder / "report.txt").write_text("r")
                sent_files: list[dict] = []

                async def send_file(_into=sent_files, **kwargs):
                    _into.append(kwargs)
                    return {"content": [{"type": "text", "text": "sent"}]}

                runner._dispatcher.register("send_file", send_file, _SEND_FILE_SCHEMA)
                if owner_sends:
                    runner._settings._owner_sends_mode = "on"
                else:
                    runner.set_goal_lift(lambda turn, tool: True)
                call = {"file_path": str(folder / "report.txt"), "cleanup": flag}
                assert runner.sends_to_owner(ctx, "send_file", call) is (owner_sends and sends)
                results, _messages = await _loop(runner, call, ctx, name="send_file")
                assert sent_files == ([{**call, "cleanup": False}] if sends else [])
                code = "owner_cleanup" if owner_sends else "grant_cleanup"
                assert (f"({code})" in (results[0].error or "")) is (not sends)
    finally:
        tool_guard.install(saved)
