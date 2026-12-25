"""A model answer whose stream breaks in the middle ends as failed with the text so far. It is never asked for again,
which would show its beginning twice and could run a tool twice.

The real client and a cut HTTP body, the real app, runner and chat table (tests/test_owner_chat_whole.py)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from test_entry_gate_routes import OWNER_VALUE
from test_owner_chat_whole import OWNER_CHAT, World

from nous.api import anthropic_client
from nous.config import Settings
from nous.telegram_bot import NousTelegramBot

START = {
    "type": "message_start",
    "message": {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 3, "output_tokens": 1},
    },
}


def text(words: str, index: int = 0) -> list[dict[str, Any]]:
    return [
        {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": words}},
    ]


def tool(call: str, index: int = 1) -> list[dict[str, Any]]:
    block = {"type": "tool_use", "id": call, "name": "web_search", "input": {}}
    return [
        {"type": "content_block_stop", "index": index - 1},
        {"type": "content_block_start", "index": index, "content_block": block},
        {"type": "content_block_delta", "index": index, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
        {"type": "content_block_stop", "index": index},
    ]


def end(reason: str = "end_turn") -> list[dict[str, Any]]:
    return [
        {
            "type": "message_delta",
            "delta": {"stop_reason": reason, "stop_sequence": None},
            "usage": {"output_tokens": 7},
        },
        {"type": "message_stop"},
    ]


class Api(httpx.AsyncBaseTransport):
    """Each request gets the next list of events. One without an end breaks off with a read timeout."""

    def __init__(self, *answers: list[dict[str, Any]]) -> None:
        self.answers = list(answers)
        self.bodies: list[dict[str, Any]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(await request.aread()))
        events = self.answers.pop(0)

        async def body() -> AsyncIterator[bytes]:
            for event in events:
                yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
            if not events or events[-1]["type"] != "message_stop":
                raise httpx.ReadTimeout("cut")

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())


async def connect(monkeypatch: Any, backend: str, *answers: list[dict[str, Any]]) -> tuple[Any, Api]:
    api = Api(*answers)
    monkeypatch.setattr(anthropic_client, "_build_transport_with_env_proxies", lambda **_: (api, {}))
    monkeypatch.setattr(anthropic_client, "_retry_delay", lambda *_: 0)
    client = anthropic_client.create_client(Settings(_env_file=None, api_backend=backend, ANTHROPIC_API_KEY="test-key"))
    await client.start()
    return client, api


async def telegram(world: World, words: str) -> str:
    """What the owner reads in Telegram at the end."""
    chat = int(OWNER_CHAT)
    bot = NousTelegramBot("t", "http://nous", {chat}, owner_chat_id=chat, owner_route_secret=OWNER_VALUE)
    bot._http = httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app))
    bot._tg = AsyncMock(return_value={"message_id": 1})
    await bot._chat_streaming(chat, words)
    return [c.kwargs["params"]["text"] for c in bot._tg.await_args_list if "text" in c.kwargs["params"]][-1]


THINKING = {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}
CUT = {
    "text": [START, *text("Water the mint tod")],
    "tool": [START, *text("Water the mint tod"), *tool("toolu_a")],
    "thinking": [START, THINKING],
    "start": [START],
}
ANSWER = [START, *text("Water the mint today."), *end()]


@pytest.mark.parametrize("backend", ["httpx", "sdk"])
@pytest.mark.parametrize("cut", CUT)
async def test_an_answer_that_breaks_off_is_not_asked_for_again(
    db: Any, monkeypatch: Any, backend: str, cut: str
) -> None:
    said = ["Water the mint tod"] if cut in ("text", "tool") else []
    for where in ("app", "telegram"):
        world = World(db)
        client, api = await connect(monkeypatch, backend, CUT[cut], ANSWER)
        world.runner._api = client
        try:
            if where == "app":
                await world.say("Hi")
            else:
                shown = await telegram(world, "Hi")
                assert shown.count("Water") == len(said)
            [answer] = [m for m in await world.settled() if m["role"] == "assistant"]
        finally:
            await client.close()
        assert len(api.bodies) == 1
        assert (answer["status"], [p["text"] for p in answer["parts"]]) == ("failed", said)
        [conversation] = world.runner._conversations.values()
        assert conversation.messages[-1].content.count("Water") == len(said)
        world.dispatcher.dispatch.assert_not_awaited()


async def test_a_stream_that_breaks_before_its_first_event_is_asked_for_again(db: Any, monkeypatch: Any) -> None:
    world = World(db)
    client, api = await connect(monkeypatch, "httpx", [], ANSWER)
    world.runner._api = client
    await world.say("Hi")
    [answer] = [m for m in await world.settled() if m["role"] == "assistant"]
    await client.close()
    assert len(api.bodies) == 2
    assert (answer["status"], [p["text"] for p in answer["parts"]]) == ("done", ["Water the mint today."])


@pytest.mark.parametrize("backend", ["httpx", "sdk"])
async def test_background_work_never_gets_blocks_of_two_answers(monkeypatch: Any, backend: str) -> None:
    client, api = await connect(monkeypatch, backend, CUT["tool"], ANSWER)
    ask = [{"role": "user", "content": "Hi"}]
    payload = {"model": "claude-sonnet-5-5", "max_tokens": 50, "system": "s", "messages": ask}
    with pytest.raises((RuntimeError, httpx.ReadTimeout), match="cut"):
        await client.call_streaming_aggregated(payload)
    await client.close()
    assert len(api.bodies) == 1
