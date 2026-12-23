"""F127: the owner's Telegram chat and the companion app are one conversation, end to end.

Real REST app (create_app), real AgentRunner and real chat table (the shared ``db`` fixture); only the model client and
the cognitive layer are faked, as tests/test_session_lock.py and tests/test_streaming.py do.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from test_entry_gate_routes import OWNER_DIGEST, OWNER_VALUE, _send

from nous.api.owner_chat import Turn
from nous.api.rest import create_app
from nous.api.runner import AgentRunner, StreamEvent
from nous.cognitive.schemas import FrameSelection, TurnContext
from nous.config import Settings
from nous.storage.models import ChatMessage
from nous.telegram_bot import NousTelegramBot

OWNER_CHAT = "4242"
HEADERS = {"X-Nous-Owner-Secret": OWNER_VALUE, "content-type": "application/json"}


def ev(kind: str, text: str = "", **kw: Any) -> StreamEvent:
    return StreamEvent(type=kind, text=text, **kw)


async def reply(model: Model, last: str) -> AsyncIterator[StreamEvent]:
    """The model answers "re: <message>" in two halves; a message in ``model.held`` waits between them."""
    words = f"re: {last}"
    yield ev("text_delta", words[: len(words) // 2])
    if last in model.held:
        await model.release.wait()
    await asyncio.sleep(0.02)
    yield ev("text_delta", words[len(words) // 2 :])
    yield ev("done", stop_reason="end_turn")


class Model:
    """The model client: records what each call was given and how many run at once."""

    def __init__(self) -> None:
        self.calls: list[list[tuple[str, str]]] = []
        self.payloads: list[dict] = []
        self.running = self.peak = 0
        self.held: set[str] = set()
        self.release = asyncio.Event()
        self.script = reply

    async def stream(self, payload: dict[str, Any], **_kw: Any) -> AsyncIterator[StreamEvent]:
        def text(content: Any) -> str:
            return content if isinstance(content, str) else "".join(b.get("text", "") for b in content)

        self.payloads.append(copy.deepcopy(payload))
        messages = copy.deepcopy(payload["messages"])
        self.calls.append([(m["role"], text(m["content"])) for m in messages])
        last = next(t for r, t in reversed(self.calls[-1]) if r == "user")
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            async for event in self.script(self, last):
                yield event
        finally:
            self.running -= 1

    def seen(self, call: int) -> list[str]:
        return [text for _, text in self.calls[call]]


class World:
    def __init__(self, db: Any, *, on: bool = True, censor: bool = False) -> None:
        self.model = Model()
        frame = FrameSelection(frame_id="conversation", frame_name="Conversation", confidence=0.9, match_method="x")
        context = TurnContext(
            system_prompt="base", frame=frame, censor_blocked=censor, censor_block_reason="refused" if censor else None
        )
        self.cognitive = AsyncMock()
        self.cognitive.pre_turn.return_value = context
        self.cognitive.session_writes_no_memory = MagicMock(return_value=False)
        self.settings = Settings(
            _env_file=None,
            ANTHROPIC_API_KEY="test-key",
            agent_id=f"whole-{uuid4().hex[:8]}",  # one agent per test: the chat table is shared
            telegram_chat_id=OWNER_CHAT,
            owner_route_secret_sha256=OWNER_DIGEST,
            companion_chat_enabled=on,
        )
        heart = AsyncMock()
        heart.load_conversation_state.return_value = None
        self.runner = AgentRunner(self.cognitive, MagicMock(), heart, self.settings)
        self.dispatcher = MagicMock()
        self.dispatcher.available_tools.return_value = [{"name": "web_search", "description": "s", "input_schema": {}}]
        self.dispatcher.dispatch = AsyncMock(return_value=("a result", False))
        self.runner.set_dispatcher(self.dispatcher)
        self.runner._api = self.model
        self.db = db
        self.begun: set[int] = set()
        self.ended: set[int] = set()
        self.app = create_app(
            self.runner, SimpleNamespace(), heart, SimpleNamespace(), db, self.settings,
            heartbeat_runner=SimpleNamespace(finding_store=None),
        )  # fmt: skip
        self.watch()

    def watch(self) -> None:
        """Note each reply begun and ended. A test waits on these, not on the table: the SQLite test engine has one
        connection for all sessions, so a read closing in the middle of a save would undo it."""
        chat = self.app.state.owner_chat
        begin, finish = chat._begin, chat.finish

        async def begun(*args: Any, **kw: Any) -> Any:
            turn = await begin(*args, **kw)
            self.begun.add(turn if isinstance(turn, int) else turn.id)
            return turn

        async def ended(turn: Any, *args: Any, **kw: Any) -> None:
            await finish(turn, *args, **kw)
            self.ended.add(turn.id)

        chat._begin, chat.finish = begun, ended

    def sessions(self) -> list[str]:
        return [c.args[1] for c in self.cognitive.pre_turn.call_args_list]

    async def telegram(self, text: str, session: str) -> str:
        body = {"message": text, "platform": "telegram", "chat_id": int(OWNER_CHAT), "session_id": session}
        response = await _send(self.app, "POST", "/chat/stream", headers=HEADERS, content=json.dumps(body))
        assert response.status_code == 200, response.text
        return response.text

    async def say(self, text: str) -> int:
        response = await _send(self.app, "POST", "/conversation/messages", headers=HEADERS, json={"text": text})
        assert response.status_code == 202, response.text
        return response.json()["id"]

    async def post(self, path: str) -> None:
        assert (await _send(self.app, "POST", path, headers=HEADERS)).status_code in (200, 202)

    async def messages(self) -> list[dict[str, Any]]:
        response = await _send(self.app, "GET", "/conversation/messages?limit=100", headers=HEADERS)
        return response.json()["messages"]

    async def settled(self) -> list[dict[str, Any]]:
        """The chat once every reply is saved as ended."""
        await until(lambda: self.begun <= self.ended)
        return await self.messages()

    async def rows(self) -> list[ChatMessage]:
        async with self.db.session() as s:
            found = await s.execute(
                select(ChatMessage).where(ChatMessage.agent_id == self.settings.agent_id).order_by(ChatMessage.id)
            )
            return list(found.scalars())


async def until(condition: Any) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


def sse_text(stream: str) -> str:
    """The text the stream says, from its data events."""
    return "".join(json.loads(line[6:]).get("text") or "" for line in stream.splitlines() if line.startswith("data: "))


@pytest.fixture
def world(db: Any) -> World:
    return World(db)


# ---------------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_telegram_message_then_app_message_reach_the_model_in_order(world: World) -> None:
    await world.telegram("first", "bot-made-up-1")
    await world.say("second")
    await world.settled()
    assert world.model.seen(1) == ["first", "re: first", "second"]
    assert len(set(world.sessions())) == 1 and "bot-made-up-1" not in world.sessions()


@pytest.mark.asyncio
async def test_app_message_then_telegram_message_with_a_new_session_id_reach_the_model_in_order(world: World) -> None:
    await world.say("first")
    await world.settled()
    await world.telegram("second", "bot-made-up-2")
    assert world.model.seen(1) == ["first", "re: first", "second"]
    assert len(set(world.sessions())) == 1 and "bot-made-up-2" not in world.sessions()


@pytest.mark.asyncio
async def test_messages_sent_at_the_same_moment_are_answered_one_after_the_other(world: World) -> None:
    stream, _ = await asyncio.gather(world.telegram("from telegram", "bot-3"), world.say("from the app"))
    chat = await world.settled()
    assert world.model.peak == 1
    assert sse_text(stream) == "re: from telegram"
    users = {m["id"]: m["parts"][0]["text"] for m in chat if m["role"] == "user"}
    answers = [m for m in chat if m["role"] == "assistant"]
    assert sorted(users.values()) == ["from telegram", "from the app"]
    assert [(m["status"], m["parts"][0]["text"]) for m in answers] == [
        ("done", f"re: {users[m['reply_to']]}") for m in answers
    ]
    first, second = world.model.seen(0)[-1], world.model.seen(1)
    assert second == [first, f"re: {first}", second[-1]]


def test_only_a_running_reply_of_the_app_in_the_same_session_is_ahead(world: World) -> None:
    chat = world.app.state.owner_chat
    mine = Turn(5, "telegram", "s")
    for other, ahead in (
        (Turn(4, "companion", "s"), True),
        (Turn(6, "companion", "s"), False),
        (Turn(4, "companion", "another"), False),
        (Turn(4, "telegram", "s"), False),
        (Turn(4, "companion", "s", finished=True), False),
    ):
        chat._turns = {other.id: other, mine.id: mine}
        assert chat.behind_the_app(mine) is ahead, other


@pytest.mark.parametrize("line_fails", [False, True])
@pytest.mark.asyncio
async def test_telegram_is_told_when_a_reply_for_the_app_comes_first(world: World, line_fails: bool) -> None:
    line = "Nous is still answering a message from the companion app. Yours has arrived and waits its turn."
    chat = int(OWNER_CHAT)

    async def app(scope: Any, receive: Any, send: Any) -> None:
        async def slow(message: Any) -> None:
            if b'"waiting"' in message.get("body", b""):
                await world.say("while the line is on its way")
            await send(message)

        await world.app(scope, receive, slow)

    async def telegram(_method: str, params: dict[str, Any]) -> dict[str, Any]:
        if line_fails and params.get("text") == line:
            raise httpx.ConnectError("no network for a moment")
        return {"message_id": 1}

    bot = NousTelegramBot("t", "http://nous", {chat}, owner_chat_id=chat, owner_route_secret=OWNER_VALUE)
    bot._http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    bot._tg = AsyncMock(side_effect=telegram)

    def sent() -> list[str]:
        return [call.kwargs["params"]["text"] for call in bot._tg.await_args_list if call.args[0] == "sendMessage"]

    world.model.held.add("from the app")
    await world.say("from the app")
    await until(lambda: world.model.running == 1)
    waiting = asyncio.create_task(bot._chat_streaming(chat, "from telegram"))
    await until(lambda: len(world.begun) == 3)
    world.model.release.set()
    await waiting
    assert len(sent()) == 2 and sent()[0] == line and sent()[1].startswith("re: ")  # then the answer
    await world.settled()
    asked = [call[-1][1] for call in world.model.calls]
    assert asked == ["from the app", "from telegram", "while the line is on its way"]
    await bot._chat_streaming(chat, "nothing is ahead")
    assert sent().count(line) == 1


@pytest.mark.asyncio
async def test_new_chat_during_a_reply_lets_it_finish_and_starts_the_next_message_empty(world: World) -> None:
    world.model.held.add("running")
    await world.say("running")
    await until(lambda: world.model.running == 1)
    await world.post("/conversation/new")
    world.model.release.set()
    chat = await world.settled()
    assert [(m["status"], m["parts"][0]["text"]) for m in chat if m["role"] == "assistant"] == [("done", "re: running")]
    await until(lambda: world.cognitive.end_session.await_count == 1)
    await world.say("fresh")
    await world.settled()
    assert world.model.seen(1) == ["fresh"]
    assert world.cognitive.end_session.await_count == 1
    assert world.cognitive.end_session.await_args.args[1] == world.sessions()[0] != world.sessions()[1]


@pytest.mark.asyncio
async def test_stop_in_the_middle_of_an_answer_keeps_the_text_so_far_and_the_session_goes_on(world: World) -> None:
    world.model.held.add("stop me")
    reply_id = await world.say("stop me")
    await until(lambda: world.app.state.owner_chat._turns[reply_id].parts)
    await world.post(f"/conversation/messages/{reply_id}/stop")
    [answer] = [m for m in await world.settled() if m["role"] == "assistant"]
    assert (answer["status"], answer["parts"][0]["text"]) == ("stopped", "re: s")
    await world.say("again")
    last = [m for m in await world.settled() if m["role"] == "assistant"][-1]
    assert (last["status"], last["parts"][0]["text"]) == ("done", "re: again")
    assert len(set(world.sessions())) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["tool call", "model error", "refused"])
async def test_telegram_stream_is_the_same_with_the_switch_on_and_off(db: Any, case: str) -> None:
    async def tool(model: Model, last: str) -> AsyncIterator[StreamEvent]:
        if len(model.calls) == 1:
            yield ev("text_delta", "Let me look. ")
            yield ev("tool_start", tool_name="web_search", tool_id="t1", block_index=1)
            yield ev("tool_input_delta", '{"query": "x"}', block_index=1)
            yield ev("block_stop", block_index=1)
            yield ev("done", stop_reason="tool_use")
        else:
            async for event in reply(model, last):
                yield event

    async def broken(model: Model, last: str) -> AsyncIterator[StreamEvent]:
        yield ev("text_delta", "partial ")
        yield ev("error", "overloaded_error: Overloaded")

    def data(stream: str) -> list[dict[str, Any]]:  # the events; ids and keepalive comments are no part of them
        return [json.loads(line[6:]) for line in stream.splitlines() if line.startswith("data: ")]

    streams = []
    for on in (True, False):
        w = World(db, on=on, censor=case == "refused")
        w.model.script = {"tool call": tool, "model error": broken}.get(case, reply)
        streams.append(data(await w.telegram("hello", "bot-6")))
        if case == "tool call":
            assert w.dispatcher.dispatch.await_count == 1
        if on:
            [kept] = [m["status"] for m in await w.settled() if m["role"] == "assistant"]
            assert kept == {"tool call": "done", "model error": "failed", "refused": "done"}[case]
    assert streams[0] == streams[1] and streams[0]
    assert all(e["type"] not in ("tool_run", "work_start") for e in streams[0])
    assert all("reason" not in e and "is_error" not in e for e in streams[0])
    assert streams[0][-1]["type"] == {"tool call": "done", "model error": "error", "refused": "done"}[case]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("given", "failed", "sent"),
    [
        ({"file_path": "/work/week_2.pdf"}, False, ["Sent to Telegram: week_2.pdf"]),
        ({"file_path": "/work/week_2.pdf"}, True, []),
        ({"caption": "a call that names no file"}, False, []),
    ],
)
async def test_a_reply_says_which_file_went_to_telegram(
    world: World, given: dict[str, str], failed: bool, sent: list[str]
) -> None:
    saved: list[str] = []

    async def sends_a_file(model: Model, _last: str) -> AsyncIterator[StreamEvent]:
        if len(model.calls) == 1:
            yield ev("text_delta", "Here is the week.")
            yield ev("tool_start", tool_name="send_file", tool_id="t1", block_index=1)
            yield ev("tool_input_delta", json.dumps(given), block_index=1)
            yield ev("block_stop", block_index=1)
            yield ev("done", stop_reason="tool_use")
        else:
            saved.extend(r.parts[0]["text"] for r in await world.rows() if r.role == "assistant")
            yield ev("text_delta", "Anything else?")
            yield ev("done", stop_reason="end_turn")

    world.model.script = sends_a_file
    world.dispatcher.available_tools.return_value = [{"name": "send_file", "description": "s", "input_schema": {}}]
    world.dispatcher.dispatch.return_value = ("the tool's own words", failed)
    await world.say("send me the week")
    answer = (await world.settled())[-1]
    assert answer["status"] == "done"
    assert answer["parts"] == [{"type": "text", "text": "\n\n".join(["Here is the week.", *sent, "Anything else?"])}]
    assert saved == ["\n\n".join(["Here is the week.", *sent])]  # at once, before the model goes on
    # No goal's delivery is bound to a chat call, so none is answered "Already delivered" with nothing sent.
    assert world.dispatcher.dispatch.await_args.kwargs["outcome"].telegram_delivery is None


@pytest.mark.asyncio
async def test_switch_turned_off_during_an_app_reply_still_ends_and_saves_it(world: World) -> None:
    world.model.held.add("running")
    await world.say("running")
    await until(lambda: world.model.running == 1)
    world.settings.companion_chat_enabled = False
    world.model.release.set()
    await until(lambda: world.begun <= world.ended)
    [asked, answer] = sorted(await world.rows(), key=lambda r: r.id)
    assert (answer.status, answer.parts) == ("done", [{"type": "text", "text": "re: running"}])
    await world.telegram("later", "bot-own-7")
    assert world.sessions()[-1] == "bot-own-7"
    assert world.model.seen(1) == ["later"]
    assert len(await world.rows()) == 2  # nothing more is kept


CHART = {
    "kind": "bar",
    "title": "Orders",
    "unit": "pcs",
    "labels": ["Bowls", "Plates"],
    "series": [{"name": "Count", "values": [4, 5]}],
}


def chart_script(data):
    async def script(model, last):
        if len(model.calls) % 2:
            yield ev("tool_start", tool_name="show_chart", tool_id="t1", block_index=0)
            yield ev("tool_input_delta", json.dumps(data), block_index=0)
            yield ev("block_stop", block_index=0)
            yield ev("done", stop_reason="tool_use")
        else:
            yield ev("text_delta", "Plates led.")
            yield ev("done", stop_reason="end_turn")

    return script


@pytest.mark.asyncio
async def test_charts_share_a_cache_prefix_and_persist_in_both_origins(world):
    from nous.api.execution_context import ExecutionContext

    world.settings.cache_split_system_prompt = True
    world.cognitive.pre_turn.return_value.sections_by_tier = {"static": "Stable", "dynamic": "Here"}
    world.model.script = chart_script(dict(CHART, color="discard"))
    await world.telegram("Compare the rows", "s")
    await world.say("Compare again")
    await world.settled()
    tg, tg_result, app, app_result = world.model.payloads
    assert json.dumps(tg["tools"]) == json.dumps(app["tools"])
    assert json.dumps(tg["system"][:-1]) == json.dumps(app["system"][:-1])
    assert "Stable" in str(tg["system"][:-1])
    [schema] = [t for t in app["tools"] if t["name"] == "show_chart"]
    assert schema["description"] and not schema.get("defer_loading")
    assert "Bowls: 4 pcs" in str(tg_result["messages"][-1])
    assert "Shown in the reply." in str(app_result["messages"][-1])
    for kind in ("background", "heartbeat_check", "subtask"):
        tools = world.runner._offered_tools(
            ExecutionContext(kind=kind, session_id="s"),
            "task",
            is_subtask=kind == "subtask",
            tool_filter=None,
            refuse_active=False,
        )
        assert all(t["name"] != "show_chart" for t in tools)
    replies = [row for row in await world.rows() if row.role == "assistant"]
    assert [row.origin for row in replies] == ["telegram", "companion"]
    for row in replies:
        assert row.parts == [{"type": "chart", "chart": CHART}, {"type": "text", "text": "Plates led."}]
        assert row.steps["items"][0]["label"] == "Drew a chart"

    async def first(query):
        response = await _send(world.app, "GET", "/conversation/messages" + query, headers=HEADERS)
        return [m["parts"][0] for m in response.json()["messages"] if m["role"] == "assistant"]

    assert await first("?charts=1") == [{"type": "chart", "chart": CHART}] * 2
    assert all("| Bowls | 4 |" in p["text"] for p in await first("?tables=1"))
    assert all("- Bowls — 4" in p["text"] for p in await first(""))
    assert await first("?charts=true") == await first("")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"kind": "pie"},
        {"title": "x" * 81},
        {"labels": ["A"]},
        {"series": [{"name": "A", "values": ["four", 3]}]},
        {"series": [{"name": "A", "values": [float("inf"), 3]}]},
    ],
)
async def test_bad_chart_is_a_tool_error_and_a_failed_step(world, change):
    world.model.script = chart_script(dict(CHART, **change))
    await world.say("Draw")
    await world.settled()
    result = world.model.payloads[1]["messages"][-1]["content"][0]
    assert result["is_error"] and result["content"]
    row = (await world.rows())[-1]
    assert row.parts == [{"type": "text", "text": "Plates led."}]
    assert row.steps["items"][0]["state"] == "failed"


@pytest.mark.asyncio
async def test_a_platform_name_does_not_enable_charts_for_a_guest(world):
    await _send(world.app, "POST", "/chat/stream", json={"message": "Hi", "platform": "companion"})
    assert "show_chart" not in str(world.model.payloads[0]["tools"])
