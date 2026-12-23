"""F127: the chat routes with the owner's shared chat off and on. No database: the chat's store is replaced by
stand-ins, as tests/test_entry_gate_routes.py does for the rest."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from starlette.routing import Route
from test_entry_gate_routes import (
    MESSAGE,
    PROOFS,
    PROXY_VALUE,
    _rest_app,
    _Runner,
    _send,
    _settings,
)

from nous.api.owner_chat import OwnerChat, Turn

SHARED = "shared-session"
OWNER_CHAT = {"message": MESSAGE, "platform": "telegram", "chat_id": 42, "session_id": "tg-old"}


class _Flag:
    """The settings with ``companion_chat_enabled`` set (it is read at every use)."""

    def __init__(self, settings: object, on: bool) -> None:
        self._settings, self.companion_chat_enabled = settings, on

    def __getattr__(self, name: str) -> object:
        return getattr(self._settings, name)


def _app(tmp_path, on: bool, runner: _Runner | None = None):
    runner = runner or _Runner()
    app = _rest_app(tmp_path, "warn", runner=runner, telegram_chat_id="42")
    chat: OwnerChat = app.state.owner_chat
    chat._settings = _Flag(chat._settings, on)
    chat.kept = []  # what _begin was asked to keep
    chat.lookups = []  # session ids asked about

    async def begin(origin: str, text: str, client_id: str | None = None, *, telegram=None) -> Turn:
        chat.kept.append(text)
        chat.received = telegram
        chat._turns[7] = Turn(id=7, origin=origin, session_id=SHARED)
        return chat._turns[7]

    async def ours(session_id: object) -> bool:
        chat.lookups.append(session_id)
        return session_id == SHARED

    chat._begin, chat._is_ours, chat._save = begin, ours, AsyncMock()
    return app, chat, runner


def _headers(proof: str) -> dict[str, str]:
    return PROOFS[proof]


async def _call(app, method: str, path: str, proof: str, body: dict | None = None):
    kw = {"content": json.dumps(body).encode()} if body is not None else {}
    return await _send(app, method, path, headers=_headers(proof), **kw)


async def test_off_changes_nothing(tmp_path) -> None:
    app, chat, runner = _app(tmp_path, on=False)
    response = await _call(app, "POST", "/chat", "owner", OWNER_CHAT)
    assert response.json()["session_id"] == "tg-old"
    stream = await _call(app, "POST", "/chat/stream", "owner", OWNER_CHAT)
    assert stream.status_code == 200 and runner.streams == ["tg-old"]
    ended = await _call(app, "DELETE", f"/chat/{SHARED}", "none")
    assert ended.status_code == 200 and runner.end_conversation.await_count == 1
    assert chat.kept == [] and chat.lookups == []
    chat._save.assert_not_awaited()


async def test_a_picture_without_a_caption_is_not_kept_as_a_question(tmp_path) -> None:
    app, chat, runner = _app(tmp_path, on=True)
    picture = {"filename": "photo_u.jpg", "media_type": "image/jpeg", "data_base64": "aGk="}
    await _call(app, "POST", "/chat", "owner", {**OWNER_CHAT, "message": "", "attachments": [picture]})
    assert chat.kept == [""] and chat.received[0].content_type == "image"
    assert runner.run_turn.await_args.args[1] == "What can you tell me about this?"


async def test_a_proven_telegram_call_joins_and_is_kept(tmp_path) -> None:
    app, chat, runner = _app(tmp_path, on=True)
    body = {**OWNER_CHAT, "attachments": [{"filename": "a.txt", "media_type": "text/plain", "data_base64": "aGk="}]}
    response = await _call(app, "POST", "/chat", "owner", body)
    assert response.json()["session_id"] == SHARED
    assert runner.run_turn.await_args.args[0] == SHARED
    assert chat.kept == [MESSAGE] and chat.received[0].filename == "a.txt"
    saved = chat._save.await_args.args
    assert saved[1] == "done" and saved[0].parts == [{"type": "text", "text": "hello"}]


async def test_a_card_made_in_a_call_without_a_stream_is_part_of_its_reply(tmp_path) -> None:
    app, chat, runner = _app(tmp_path, on=True)
    answer = runner.run_turn.return_value

    async def run_turn(session_id: str, *_args: object, **_kw: object) -> object:
        chat._shown(session_id, "card", "Card", "app")
        return answer

    runner.run_turn.side_effect = run_turn
    await _call(app, "POST", "/chat", "owner", OWNER_CHAT)
    assert [part["type"] for part in chat._save.await_args.args[0].parts] == ["surface", "text"]


async def test_a_failed_reply_is_kept_as_failed(tmp_path) -> None:
    app, chat, runner = _app(tmp_path, on=True)
    runner.run_turn.side_effect = RuntimeError("boom")
    response = await _call(app, "POST", "/chat", "owner", OWNER_CHAT)
    assert response.status_code == 500
    assert chat._save.await_args.args[1] == "failed"


async def test_a_proven_stream_joins_and_is_kept(tmp_path) -> None:
    app, chat, runner = _app(tmp_path, on=True)
    response = await _call(app, "POST", "/chat/stream", "owner", OWNER_CHAT)
    assert "hello" in response.text and runner.streams == [SHARED]
    assert chat._save.await_args.args[1] == "done"


@pytest.mark.parametrize("proof", ["none", "wrong", "proxy-text"])
async def test_an_unproven_call_gets_neither_the_session_nor_the_channel(tmp_path, proof: str) -> None:
    app, chat, runner = _app(tmp_path, on=True)
    body = {"message": MESSAGE, "session_id": SHARED, "channel": "telegram:42"}
    response = await _call(app, "POST", "/chat", proof, body)
    assert response.status_code == 200
    assert response.json()["session_id"] not in (SHARED, "")
    context = runner.run_turn.await_args.kwargs["context"]
    assert context.channel is None and chat.kept == []
    await _call(app, "POST", "/chat/stream", proof, body)
    assert runner.streams and SHARED not in runner.streams


async def test_an_unproven_call_cannot_end_the_shared_chat(tmp_path) -> None:
    app, chat, runner = _app(tmp_path, on=True)
    refused = await _call(app, "DELETE", f"/chat/{SHARED}", "none")
    assert refused.status_code == 403 and refused.json() == {"error": "forbidden"}
    assert runner.end_conversation.await_count == 0
    other = await _call(app, "DELETE", "/chat/someone-else", "none")
    assert other.status_code == 200
    mine = await _call(app, "DELETE", f"/chat/{SHARED}", "owner")
    assert mine.status_code == 200 and runner.end_conversation.await_count == 2


async def test_the_mcp_path_gets_a_session_of_its_own(tmp_path) -> None:
    from mcp.types import CallToolRequest, CallToolRequestParams

    from nous.api.mcp import create_mcp_server

    app, chat, runner = _app(tmp_path, on=True)
    manager = create_mcp_server(
        runner, SimpleNamespace(), SimpleNamespace(), _settings(tmp_path), guest_session=chat.guest_session
    )
    handler = manager.server.request_handlers[CallToolRequest]
    params = CallToolRequestParams(name="nous_chat", arguments={"message": "hi", "session_id": SHARED})
    request = CallToolRequest(method="tools/call", params=params)
    await handler(request)
    assert runner.run_turn.await_args.args[0] != SHARED
    chat._settings.companion_chat_enabled = False
    await handler(request)
    assert runner.run_turn.await_args.args[0] == SHARED


def _request(app, path: str) -> tuple[Route, Request]:
    """The route and a request of the owner's Telegram chat, to call the endpoint without a client."""
    route = next(r for r in app.routes if getattr(r, "path", "") == path)
    payload = json.dumps(OWNER_CHAT).encode()

    async def receive() -> dict:
        return {"type": "http.request", "body": payload, "more_body": False}

    headers = [(k.lower().encode(), v.encode()) for k, v in _headers("owner").items()]
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": headers,
        "query_string": b"",
        "client": ("1.2.3.4", 1),
        "app": app,
        "state": {},
    }
    return route, Request(scope, receive)


@pytest.mark.parametrize("answered", [False, True])
async def test_a_call_cut_off_by_a_stop_is_not_kept_as_failed(tmp_path, answered: bool) -> None:
    """Cut off while the work runs: interrupted. Cut off while the finished answer is saved: it is saved."""
    app, chat, runner = _app(tmp_path, on=True)
    reached, go, saved = asyncio.Event(), asyncio.Event(), []
    answer = runner.run_turn.return_value

    async def run_turn(*_args: object, **_kw: object) -> object:
        if not answered:
            reached.set()
            await go.wait()
        return answer

    async def save(turn: object, status: str) -> bool:
        if answered:
            reached.set()
            await go.wait()
        saved.append((status, [p["text"] for p in turn.parts]))
        return True

    runner.run_turn.side_effect = run_turn
    chat._save = save
    route, request = _request(app, "/chat")
    call = asyncio.create_task(route.endpoint(request))
    await asyncio.wait_for(reached.wait(), 5)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    go.set()
    while chat._turns:
        await asyncio.sleep(0)
    assert saved == ([("done", ["hello"])] if answered else [("interrupted", [])])


async def test_a_client_that_goes_away_leaves_no_running_reply(tmp_path) -> None:
    app, chat, runner = _app(tmp_path, on=True)
    route, request = _request(app, "/chat/stream")
    never = (await route.endpoint(request)).body_iterator
    await never.aclose()  # closed before it ran: nothing was opened
    assert chat.kept == []
    route, request = _request(app, "/chat/stream")
    started = (await route.endpoint(request)).body_iterator
    await started.__anext__()
    await started.aclose()
    assert chat._save.await_args.args[1] == "interrupted"


async def test_the_routes_answer_by_state_and_proof(tmp_path) -> None:
    app, chat, _ = _app(tmp_path, on=False)
    off = await _call(app, "GET", "/conversation/messages", "owner")
    assert off.status_code == 404 and off.json()["error"]["code"] == "CHAT_OFF"
    chat._settings.companion_chat_enabled = True
    assert (await _call(app, "GET", "/conversation/messages", "none")).status_code == 403
    text = await _send(
        app,
        "POST",
        "/conversation/messages",
        headers={"X-Nous-Proxy-Secret": PROXY_VALUE, "content-type": "text/plain"},
        content=b"x",
    )
    assert text.status_code == 415


async def test_a_chart_in_a_telegram_call_without_a_stream_is_kept(tmp_path) -> None:
    app, chat, runner = _app(tmp_path, on=True)
    answer = runner.run_turn.return_value
    data = {"kind": "figures", "title": "Studio", "items": [{"label": "Kilns", "value": "2"}]}

    async def run_turn(*_args, extra_tools, **_kw):
        schema, show_chart = extra_tools["show_chart"]
        assert schema["name"] == "show_chart"
        assert await show_chart(**data) == ("Studio\nKilns: 2", False)
        return answer

    runner.run_turn.side_effect = run_turn
    await _call(app, "POST", "/chat", "owner", OWNER_CHAT)
    turn = chat._save.await_args.args[0]
    assert turn.parts == [{"type": "chart", "chart": data}, {"type": "text", "text": "hello"}]
    assert turn.steps.snapshot()["items"][0]["label"] == "Drew a chart"
