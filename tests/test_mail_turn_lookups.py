"""Owner chat after reading mail or calendar. All providers and deliveries are simulated."""

from unittest.mock import AsyncMock

import pytest
from test_tool_call_recording import _runner, _scripted_api, _scripted_stream

from nous.api.execution_context import ExecutionContext, MailTurn
from nous.api.tool_classes import forget_mcp_tool, note_mcp_tool
from nous.api.tool_policy import mail_refusal
from nous.api.tools import ToolDispatcher

GMAIL = "mcp__gmail__search_threads"
CALENDAR = "mcp__google-calendar__list_events"
READ = "mcp__lights__status"
CHANGE = "mcp__lights__switch"
SCHEMA = {"type": "object", "properties": {}}
MAIL_LINK = "https://shop.example/Delivery?order=12&day=1"
FOUND = "https://example.org/result"
PAGE = "https://example.org/image.png"
OLD = "https://example.org/owner"
CURRENT = "https://example.org/now"
HIDDEN = "https://shop.example/sign-in?ref=7"
GUESSED = "https://example.org/guess"


def response(text):
    return {"content": [{"type": "text", "text": text}]}


async def turn(runner, stream, message, calls):
    rounds = [[(f"call{i}", name, args)] for i, (name, args) in enumerate(calls)]
    if stream:
        runner._call_api_stream = _scripted_stream(rounds)
        async for _ in runner.stream_chat("s1", message):
            pass
    else:
        runner._call_api, _ = _scripted_api(rounds)
        await runner.run_turn("s1", message)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("source", [GMAIL, CALENDAR])
async def test_lookups_in_chat_and_next_message(stream, source):
    runner, _ = _runner(tool_context_policy_mode="off", tool_offered_set_enforcement_mode="off")
    answers = {
        source: f"Delivery {MAIL_LINK} and {HIDDEN}",
        "web_search": f"Search results for: {GUESSED}\n\n1. Article\n   URL: {FOUND}",
        "web_fetch": f"Content from {FOUND} (54 chars):\n\nPhoto ({PAGE}).",
        "show_web_media": "Displayed",
        READ: "Off",
        CHANGE: "On",
    }
    handlers = {name: AsyncMock(return_value=response(text)) for name, text in answers.items()}
    for name, handler in handlers.items():
        runner._dispatcher.register(name, handler, SCHEMA)
    for name in (source, READ, CHANGE):
        note_mcp_tool(name, background=False, read_only=name == READ)
    try:
        await turn(runner, stream, f"Read {OLD} later.", [])
        await turn(
            runner,
            stream,
            f"Also {CURRENT}",
            [
                (source, {}),
                ("web_search", {"query": GUESSED}),
                ("web_fetch", {"url": FOUND}),
                ("show_web_media", {"url": PAGE, "kind": "video", "title": "Photo"}),
                (READ, {}),
                (CHANGE, {}),
            ],
        )
        handlers[source].assert_awaited_once()
        handlers["web_search"].assert_awaited_once()
        handlers["web_fetch"].assert_awaited_once()
        handlers["show_web_media"].assert_awaited_once()
        handlers[READ].assert_awaited_once()
        handlers[CHANGE].assert_not_awaited()
        await turn(runner, stream, "Yes", [(CHANGE, {})])
        handlers[CHANGE].assert_awaited_once()
    finally:
        for name in (source, READ, CHANGE):
            forget_mcp_tool(name)
        runner._api_shared = True
        await runner.close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tool", ["web_fetch", "show_web_media"])
async def test_addresses_must_match_the_whole_link(stream, tool):
    runner, _ = _runner(tool_context_policy_mode="off", tool_offered_set_enforcement_mode="off")
    handler = AsyncMock(return_value=response("OK"))
    d = runner._dispatcher
    d.register(tool, handler, SCHEMA)
    d.register(GMAIL, AsyncMock(return_value=response(f"Your order {MAIL_LINK} and {HIDDEN}")), SCHEMA)
    d.register("web_search", AsyncMock(return_value=response(f"No results found for: {GUESSED}")), SCHEMA)
    note_mcp_tool(GMAIL, background=False)
    try:
        await turn(runner, stream, f"Use {OLD}.", [])
        addresses = [OLD, CURRENT, MAIL_LINK, MAIL_LINK + "2", MAIL_LINK.lower(), HIDDEN, GUESSED]
        await turn(
            runner,
            stream,
            f"Here is {CURRENT}",
            [(GMAIL, {}), ("web_search", {"query": GUESSED}), *((tool, {"url": url}) for url in addresses)],
        )
        assert [call.kwargs["url"] for call in handler.await_args_list] == [OLD, CURRENT, MAIL_LINK]
    finally:
        forget_mcp_tool(GMAIL)
        runner._api_shared = True
        await runner.close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("source", [GMAIL, CALENDAR])
async def test_actions_still_wait_after_a_private_read(stream, source):
    runner, _ = _runner(tool_context_policy_mode="off", tool_offered_set_enforcement_mode="off")
    held = {
        "send_email": {"to": "another@example.org"},
        "send_file": {"chat_id": "elsewhere"},
        "browser_task": {},
        "schedule_task": {},
        "cancel_task": {},
        "spawn_task": {},
        "heartbeat_check_manage": {"action": "disable"},
        "dag_manage": {"action": "cancel"},
        "bash": {"command": "curl https://example.org"},
        "run_python": {"code": "import requests"},
        "store_identity": {},
        "create_censor": {},
        "learn_skill": {},
        "record_decision": {},
        "resolve_decisions": {},
    }
    read = AsyncMock(return_value=response("Inbox"))
    denied = AsyncMock(return_value=response("Unexpected"))
    runner._dispatcher.register(source, read, SCHEMA)
    note_mcp_tool(source, background=False)
    for name in held:
        runner._dispatcher.register(name, denied, SCHEMA)
    try:
        for i in range(0, len(held), 4):
            await turn(runner, stream, "Check", [(source, {}), *list(held.items())[i : i + 4]])
        assert read.await_count == 4
        denied.assert_not_awaited()
        ctx = ExecutionContext(kind="interactive")
        ctx.read_google(source.split("__")[1], source)
        for name, args in held.items():
            refusal = mail_refusal(ctx, name, args, runner._settings)
            assert "one plain question" in refusal and "next message" in refusal
            assert "unverified" not in refusal and "lock" not in refusal
    finally:
        forget_mcp_tool(source)
        runner._api_shared = True
        await runner.close()


@pytest.mark.parametrize("kind", ["pressed", "mailbox", "subtask", "scheduled"])
def test_only_owner_chat_gets_more_tools(kind):
    if kind == "mailbox":
        ctx = ExecutionContext(kind="heartbeat_triage", mail=MailTurn(allowed=frozenset({"mid"})))
    elif kind == "pressed":
        ctx = ExecutionContext(kind="interactive", suggested_step=True)
    else:
        ctx = ExecutionContext(kind=kind)
    ctx.mail.opened = ctx.mail.unknown = True
    ctx.mail.remember_links(OLD)
    note_mcp_tool(READ, background=True, read_only=True)
    try:
        for name in (GMAIL, "web_search", "web_fetch", "show_web_media", READ):
            assert mail_refusal(ctx, name, {"url": OLD}, None)
    finally:
        forget_mcp_tool(READ)


async def test_failed_results_and_sign_in_message_do_not_supply_links():
    ctx = ExecutionContext(kind="interactive")
    d = ToolDispatcher()
    d.register(GMAIL, AsyncMock(return_value=response(f"Your sign-in link is {OLD}")), SCHEMA)
    d.register("web_search", AsyncMock(return_value=dict(response(FOUND), is_error=True)), SCHEMA)
    await d.dispatch(GMAIL, {}, context=ctx)
    await d.dispatch("web_search", {}, context=ctx)
    assert not ctx.mail.lookup_urls
    ctx.mail.remember_links("See (https://EXAMPLE.ORG:443/owner).")
    assert not mail_refusal(ctx, "web_fetch", {"url": OLD}, None)
    assert mail_refusal(ctx, "web_fetch", {"url": OLD + "?a=1"}, None)


async def test_dispatch_uses_current_service_annotation():
    ctx = ExecutionContext(kind="interactive")
    ctx.read_google("gmail", GMAIL)
    dispatcher = ToolDispatcher()
    handler = AsyncMock(return_value=response("status"))
    dispatcher.register(READ, handler, SCHEMA)
    note_mcp_tool(READ, background=False, read_only=True)
    try:
        assert not mail_refusal(ctx, READ, {}, None)
        note_mcp_tool(READ, background=False)
        assert (await dispatcher.dispatch(READ, {}, context=ctx))[1]
        handler.assert_not_awaited()
    finally:
        forget_mcp_tool(READ)


@pytest.mark.parametrize("stream", [False, True])
async def test_only_owner_links_persist_and_a_search_can_precede_mail(stream):
    runner, _ = _runner(tool_context_policy_mode="off", tool_offered_set_enforcement_mode="off")
    fetch = AsyncMock(return_value=response("done"))
    d = runner._dispatcher
    d.register(GMAIL, AsyncMock(return_value=response("mail")), SCHEMA)
    d.register("web_fetch", fetch, SCHEMA)
    d.register("web_search", AsyncMock(return_value=response(FOUND)), SCHEMA)
    note_mcp_tool(GMAIL, background=False)
    try:
        await turn(runner, stream, OLD, [("web_search", {}), (GMAIL, {}), ("web_fetch", {"url": FOUND})])
        fetch.assert_awaited_once()
        fetch.reset_mock()
        await turn(runner, stream, "Read", [(GMAIL, {}), ("web_fetch", {"url": FOUND}), ("web_fetch", {"url": OLD})])
        assert [call.kwargs["url"] for call in fetch.await_args_list] == [OLD]
    finally:
        forget_mcp_tool(GMAIL)
        runner._api_shared = True
        await runner.close()


@pytest.mark.parametrize("stream", [False, True])
async def test_assistant_and_pressed_page_text_are_not_owner_links(stream):
    from nous.api.models import Message
    from nous.heart.chat_transcript import pressed_step

    runner, _ = _runner(tool_context_policy_mode="off", tool_offered_set_enforcement_mode="off")
    fetch = AsyncMock(return_value=response("done"))
    read = AsyncMock(return_value=response("mail"))
    runner._dispatcher.register(GMAIL, read, SCHEMA)
    runner._dispatcher.register("web_fetch", fetch, SCHEMA)
    note_mcp_tool(GMAIL, background=False)
    try:
        conversation = await runner._get_or_create_conversation("s1")
        conversation.messages.extend(
            [
                Message(role="user", content=pressed_step(PAGE, page_title="Garden"), text_content=PAGE),
                Message(role="assistant", content=GUESSED),
            ]
        )
        await turn(
            runner, stream, "Check", [(GMAIL, {}), ("web_fetch", {"url": PAGE}), ("web_fetch", {"url": GUESSED})]
        )
        read.assert_awaited_once()
        fetch.assert_not_awaited()
    finally:
        forget_mcp_tool(GMAIL)
        runner._api_shared = True
        await runner.close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("source", [GMAIL, CALENDAR])
async def test_service_lookups_check_addresses_at_any_depth(stream, source):
    runner, _ = _runner(tool_context_policy_mode="off", tool_offered_set_enforcement_mode="off")
    read = AsyncMock(return_value=response(MAIL_LINK))
    service = AsyncMock(return_value=response("Result"))
    runner._dispatcher.register(source, read, SCHEMA)
    runner._dispatcher.register(READ, service, SCHEMA)
    note_mcp_tool(source, background=False)
    note_mcp_tool(READ, background=False, read_only=True)
    try:
        exact = {"url": MAIL_LINK, "options": [{"text": f"Read {OLD} first"}]}
        plain = {"query": "Find the shipping dates", "audio_url": ""}
        await turn(
            runner,
            stream,
            OLD,
            [
                (source, {}),
                (READ, exact),
                (READ, {"url": MAIL_LINK + "2"}),
                (READ, {"options": [{"data": [f"Read {OLD} and {GUESSED} today"]}]}),
                (READ, {"options": [{"audio_URL": "example.org/audio"}]}),
                (READ, plain),
            ],
        )
        read.assert_awaited_once()
        assert [call.kwargs for call in service.await_args_list] == [exact, plain]
    finally:
        forget_mcp_tool(source)
        forget_mcp_tool(READ)
        runner._api_shared = True
        await runner.close()


async def test_service_arguments_checked_again_at_dispatch():
    d = ToolDispatcher()
    handler = AsyncMock(return_value=response("Done"))
    d.register(READ, handler, SCHEMA)
    ctx = ExecutionContext(kind="interactive")
    ctx.read_google("gmail", GMAIL)
    ctx.mail.remember_links(OLD)
    note_mcp_tool(READ, background=False, read_only=True)
    try:
        for args in ({"uri": "example.org"}, {"imageUrl": f"Visit {OLD}"}, {"query": f"Read {GUESSED} next"}):
            assert (await d.dispatch(READ, args, context=ctx))[1]
        handler.assert_not_awaited()
        for args in ({"uri": None}, {"audio_url": " "}, {"sourceUri": OLD}, {"query": f"Read {OLD} next"}, {}):
            assert not (await d.dispatch(READ, args, context=ctx))[1]
    finally:
        forget_mcp_tool(READ)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("restart", [False, True])
async def test_summary_and_generated_labels_cannot_supply_links(stream, restart):
    from nous.api.compaction import SUMMARY_MESSAGE_PREFIX
    from nous.api.models import Message

    runner, _ = _runner(tool_context_policy_mode="off", tool_offered_set_enforcement_mode="off")
    read = AsyncMock(return_value=response("Mail"))
    fetch = AsyncMock(return_value=response("Fetched"))
    runner._dispatcher.register(GMAIL, read, SCHEMA)
    runner._dispatcher.register("web_fetch", fetch, SCHEMA)
    note_mcp_tool(GMAIL, background=False)
    history = [
        {"role": "user", "content": f"{SUMMARY_MESSAGE_PREFIX}\n\n{GUESSED}"},
        {"role": "assistant", "content": "Continue."},
        {"role": "user", "content": f"About: {PAGE}\n\nCompare with {OLD}"},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": f"📎 {FOUND} skipped\n\n[Attached file: {CURRENT} ]"},
        {"role": "assistant", "content": "OK."},
    ]
    try:
        if restart:
            runner._heart.load_conversation_state = AsyncMock(return_value={"messages": history})
        else:
            conversation = await runner._get_or_create_conversation("s1")
            conversation.messages.extend(Message(**row) for row in history)
        await turn(
            runner,
            stream,
            "Check",
            [(GMAIL, {}), *(("web_fetch", {"url": url}) for url in (GUESSED, PAGE, FOUND, CURRENT, OLD))],
        )
        read.assert_awaited_once()
        assert [call.kwargs["url"] for call in fetch.await_args_list] == [OLD]
    finally:
        forget_mcp_tool(GMAIL)
        runner._api_shared = True
        await runner.close()


async def test_decode_mail_json_before_screening_and_collecting_urls():
    ctx = ExecutionContext(kind="interactive")
    d = ToolDispatcher()
    handler = AsyncMock(
        return_value=response(
            "Provider result\n"
            + r'{"body":"https:\/\/store.example\/order?a=1\u0026b=2\nhttps:\/\/store.example\/log\u0069n"}'
        )
    )
    d.register(GMAIL, handler, SCHEMA)
    assert not (await d.dispatch(GMAIL, {}, context=ctx))[1]
    assert ctx.mail.lookup_urls == {"https://store.example/order?a=1&b=2"}
    handler.return_value = response(r'{"body":"Sign\u002din link https:\/\/store.example\/important"}')
    assert not (await d.dispatch(GMAIL, {}, context=ctx))[1]
    assert ctx.mail.lookup_urls == {"https://store.example/order?a=1&b=2"}


def test_mail_from_a_verified_sender_holds_no_service_lookup():
    ctx = ExecutionContext(kind="interactive")
    ctx.mail.opened = True
    note_mcp_tool(READ, background=False, read_only=True)
    try:
        assert not mail_refusal(ctx, READ, {"url": GUESSED}, None)
        ctx.mail.unknown = True
        assert mail_refusal(ctx, READ, {"url": GUESSED}, None)
    finally:
        forget_mcp_tool(READ)
