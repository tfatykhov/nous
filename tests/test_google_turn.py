"""Exercise the owner chat dispatcher and both runner paths with invented tool replies."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from test_tool_call_recording import _Ledger, _runner, _scripted_api, _scripted_stream

from nous.api.chat_steps import Steps
from nous.api.execution_context import ExecutionContext
from nous.api.tool_classes import forget_mcp_tool, note_mcp_tool
from nous.api.tool_policy import mail_refusal
from nous.api.tools import ToolDispatcher
from nous.cognitive.ledger_store import LedgerStore
from nous.cognitive.schemas import TurnResult
from nous.observability.recording import BoundedWriter
from nous.observability.tool_calls import ToolCallRecorder
from nous.storage.models import ExecutionLedgerEntry, ToolCallLog

MAIL = "mcp__gmail__get_message"
CAL = "mcp__google-calendar__list_events"
DRAFT = "mcp__gmail__create_draft"
ADD = "mcp__google-calendar__create_event"
EDIT = "mcp__google-calendar__update_event"
SCHEMA = {"type": "object", "properties": {}}
PRIVATE = "invented-private-text"


def response(text):
    return {"content": [{"type": "text", "text": text}]}


@pytest.mark.parametrize("source,write", [(MAIL, DRAFT), (MAIL, ADD), (CAL, ADD), (CAL, EDIT)])
async def test_read_and_write_in_one_turn(source, write):
    ctx = ExecutionContext(kind="interactive")
    dispatcher = ToolDispatcher()
    send = AsyncMock(return_value=response("saved"))
    dispatcher.register(source, AsyncMock(return_value=response(PRIVATE)), SCHEMA)
    dispatcher.register(write, send, SCHEMA)
    assert not (await dispatcher.dispatch(source, {}, context=ctx))[1]
    if write == DRAFT:
        args = {"to": ["reader@example.invalid"], "subject": "Reply", "body": "Thanks"}
        text, error = await dispatcher.dispatch(write, args, context=ctx)
        assert not error and "Nothing was sent" in text and "recipients" in text
        send.assert_awaited_once_with(**args)
        assert args["to"][0] in ctx.mail.draft_note("Done")
        assert ctx.mail.draft_note("Saved for " + args["to"][0]) == ""
    else:
        args = {"summary": "Appointment"}
        if write == EDIT:
            args["eventId"] = "existing-with-guests"
        for field in ("attendees", "addedAttendees", "attendeeEmails", "removedAttendeeEmails", "newInvitees"):
            assert (await dispatcher.dispatch(write, {**args, field: ["guest@example.invalid"]}, context=ctx))[1]
        for unsafe in ({"notificationLevel": "ALL"}, {"calendarId": "shared"}, {"location": {"guests": []}}):
            assert (await dispatcher.dispatch(write, {**args, **unsafe}, context=ctx))[1]
        assert not (await dispatcher.dispatch(write, args, context=ctx))[1]
        send.assert_awaited_once_with(**args, notificationLevel="NONE")


async def test_calendar_weather_and_explicit_outside_memory_only():
    ctx = ExecutionContext(kind="interactive")
    d = ToolDispatcher()
    save = AsyncMock(return_value=response("saved"))
    d.register("learn_fact", save, SCHEMA)
    for name in (CAL, MAIL):
        d.register(name, AsyncMock(return_value=response(PRIVATE)), SCHEMA)
    assert not (await d.dispatch(CAL, {}, context=ctx))[1]
    assert not mail_refusal(ctx, "web_search", {"query": "weather"}, None)
    assert "calendar" in mail_refusal(ctx, "web_fetch", {}, None).lower()
    assert not (await d.dispatch("learn_fact", {"content": "Friday", "category": "concept"}, context=ctx))[1]
    learned = save.await_args.kwargs
    assert learned["_outside_report"] and learned["tags"] == ["calendar"]
    assert "calendar" in learned["content"].lower()
    assert not (await d.dispatch(MAIL, {}, context=ctx))[1]
    assert not mail_refusal(ctx, "web_search", {}, None)


@pytest.mark.parametrize("mixed", [False, True])
async def test_no_automatic_fact_from_personal_or_mixed_reply(mixed):
    ctx = ExecutionContext(kind="interactive")
    ctx.mail.google.add("gmail")
    ctx.mail.opened = True
    if mixed:
        ctx.mail.sources["own"] = ("sender", "date", "message")
    runner, _ = _runner()
    runner._heart.learn = AsyncMock()
    result = TurnResult(response_text=PRIVATE)
    await runner._mail_memory(ctx, result)
    runner._heart.learn.assert_not_awaited()
    assert PRIVATE not in result.response_text


@pytest.mark.parametrize("source", [CAL, MAIL, "read_email"])
@pytest.mark.parametrize("stream", [True, False])
async def test_private_followup_is_absent_from_every_record(db, caplog, source, stream):
    from uuid import uuid4

    agent = str(uuid4())
    writer = BoundedWriter("privacy")
    r, _ = _runner(
        store=LedgerStore(db, agent, detail_enabled=True),
        tool_context_policy_mode="off",
        tool_offered_set_enforcement_mode="off",
    )
    r.set_tool_call_recorder(ToolCallRecorder(writer, db, agent, r._settings))
    ledger = r._ledgers["s1"] = _Ledger("s1")

    async def read(**args):
        if source == "read_email":
            args["_mail"].opened = True
        return response(PRIVATE)

    follow = AsyncMock(return_value=response(PRIVATE))
    r._dispatcher.register(source, read, SCHEMA)
    r._dispatcher.register("run_python", follow, SCHEMA)
    read_args = {"action": "read", "id": PRIVATE} if source == "read_email" else {}
    rounds = [
        [("first", source, read_args)],
        [("next", "run_python", {"code": f"print('{PRIVATE}')", "reason": PRIVATE})],
    ]
    events = []
    if source != "read_email":
        note_mcp_tool(source, background=False)
    try:
        if stream:
            r._call_api_stream = _scripted_stream(rounds)
            events = [e async for e in r.stream_chat("s1", "go") if e.type in ("tool_start", "tool_run", "tool_end")]
        else:
            r._call_api, _ = _scripted_api(rounds)
            await r.run_turn("s1", "go")
    finally:
        if source != "read_email":
            forget_mcp_tool(source)
        r._api_shared = True
        await r.close()
    if stream:
        steps = Steps()
        for event in events:
            steps.take(event, event.reason)
        steps.finish(broken_off=False)
        assert steps.mail and PRIVATE not in str(steps.snapshot())
    follow.assert_awaited_once()
    await writer.drain(10)
    async with db.session() as s:
        for model in (ExecutionLedgerEntry, ToolCallLog):
            rows = list(await s.scalars(select(model).where(model.agent_id == agent)))
            assert any(row.tool_name == "run_python" for row in rows)
            assert PRIVATE not in str([vars(row) for row in rows])
    assert PRIVATE not in str([ledger.actions, ledger.inputs, events, caplog.text])


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("source", ["gmail", "mail"])
async def test_asking_about_a_mail_update_is_private_before_offering_tools(stream, source, monkeypatch):
    from types import SimpleNamespace

    from test_turn_record import _TurnSpy

    from nous.heart.chat_transcript import MAIL_REPLY

    spy = _TurnSpy()
    runner, _ = _runner(recorder=spy, tool_context_policy_mode="off", tool_offered_set_enforcement_mode="off")
    runner._heart.learn = AsyncMock()
    blocked = AsyncMock(return_value=response("ran"))
    runner._dispatcher.register("web_fetch", blocked, SCHEMA)
    original = runner._offered_tools
    seen = []

    def offered(ctx, *args, **kwargs):
        seen.append(ctx)
        return original(ctx, *args, **kwargs)

    monkeypatch.setattr(runner, "_offered_tools", offered)
    about = SimpleNamespace(source_key=f"{source}:fixture", body=PRIVATE)
    rounds = [[("first", "web_fetch", {"url": "https://example.invalid", "reason": PRIVATE})]]
    try:
        if stream:
            runner._call_api_stream = _scripted_stream(rounds)
            events = [e async for e in runner.stream_chat("s1", "why?", about=about)]
            assert PRIVATE not in str(events)
            assert runner._call_api_stream.call_args_list[0].kwargs["call_context"].private_mail
        else:
            runner._call_api, _ = _scripted_api(rounds)
            await runner.run_turn("s1", "why?", about=about)
    finally:
        runner._api_shared = True
        await runner.close()
    assert seen and seen[0].mail.opened and seen[0].mail.unknown
    assert seen[0].mail.google == ({"gmail"} if source == "gmail" else set())
    assert spy.turns and spy.turns[0].reply_text == MAIL_REPLY
    seen[0].read_google("google-calendar", CAL)
    assert not mail_refusal(seen[0], "web_search", {}, None)
    assert seen[0].outside and seen[0].private_reads
    blocked.assert_not_awaited()
    assert spy.records and PRIVATE not in str(spy.records)
    runner._heart.learn.assert_not_awaited()
