"""Page questions use the same owner chat, authorization and durable replies."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from f099_support import OWNER_HEADERS
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from test_a2ui_pages import ARGS, world  # noqa: F401
from test_owner_chat import FakeRunner, ev, until

from nous.a2ui.page_publish import register_page_tool
from nous.api import owner_chat
from nous.api.execution_context import ExecutionContext
from nous.api.owner_chat import CardError, OwnerChat, build_owner_chat_routes, page_words
from nous.api.owner_guard import DEVICE_TOKEN_HEADER, DEVICE_TOKEN_PREFIX, OwnerGuard
from nous.api.tools import ToolDispatcher
from nous.storage.models import A2uiSurface, ChatMessage

MESSAGES = "/conversation/messages"
EXAMPLES = json.loads((Path(__file__).parent / "fixtures/a2ui_page_messages.json").read_text(encoding="utf-8"))


def test_page_text_contract():
    for text in EXAMPLES["askGoodTexts"]:
        assert page_words(text) == text
    for bad in [None, 77, "\ud800", EXAMPLES["askTrim"]["input"], *EXAMPLES["askRefusedTexts"]]:
        with pytest.raises(CardError) as error:
            page_words(bad)
        assert error.value.status == 422


@pytest.fixture
async def asking(world, db):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    w.st.companion_chat_enabled = True
    sid = (await w.send(title="Greenhouse\n checks", can_ask=True))["surface_id"]
    runner, guard = FakeRunner(), OwnerGuard(w.st)
    chat = OwnerChat(database=db, settings=w.st, runner=runner, guard=guard, surfaces=w.service)
    app = Starlette(routes=build_owner_chat_routes(chat, guard))
    body = {"page": dict(EXAMPLES["askSend"]["page"], surface=sid), "client_id": "tap-1"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.invalid") as client:

        async def send(payload=body, headers=OWNER_HEADERS):
            return await client.post(MESSAGES, json=payload, headers=headers)

        async def read(reply, headers=OWNER_HEADERS):
            return await client.get(f"{MESSAGES}/{reply}/page-answer", headers=headers)

        yield SimpleNamespace(**locals())
        await chat.close()


@pytest.mark.postgres_only
async def test_page_chat(asking, monkeypatch, caplog):
    a = asking
    finish = asyncio.Event()

    async def script(sid, text):
        yield ev("text_delta", "Partial")
        await finish.wait()
        yield ev("text_delta", " **answer**")
        yield ev("done")

    a.runner.script = script
    monkeypatch.setattr(owner_chat, "WAIT_SECONDS", 0.02)
    monkeypatch.setattr(owner_chat, "WAITING_MAX", 1)
    try:
        with caplog.at_level("INFO", logger="nous.api.owner_chat"):
            sent = await a.send()
            assert sent.status_code == 202
            reply = sent.json()["id"]
            await until(lambda: bool(a.runner.calls))
            waiting = await a.read(reply)
            assert waiting.headers["cache-control"] == "no-store"
            assert waiting.json() == {"status": "running"}
            assert (await a.send()).json() == sent.json()
            assert (await a.send(dict(a.body, client_id="other"))).status_code == 429
            assert len(a.runner.calls) == 1
            _, text, kwargs = a.runner.calls[0]
            assert kwargs["suggested_step"] and kwargs["page_title"] == "Greenhouse checks"
            assert text == a.body["page"]["text"]
            for path, expected in [
                (MESSAGES, {}),
                (MESSAGES + "?pages=1", {"page": {"surface": a.sid, "title": "Greenhouse checks"}}),
            ]:
                asked = (await a.client.get(path, headers=OWNER_HEADERS)).json()["messages"][0]
                assert asked["client_id"] == "next:page:tap-1"
                assert asked["parts"] == [{"type": "text", "text": text, **expected}]
            await a.w.service.close(a.sid)
            assert (await a.send()).json() == sent.json()
            finish.set()
            await until(lambda: not a.chat._turns)
            assert (await a.read(reply)).json() == {"status": "done", "text": "Partial **answer**", "more": False}
        assert a.sid in caplog.text and text not in caplog.text and "Partial" not in caplog.text
        normal = await a.chat.send("normal", "tap-1")
        await until(lambda: not a.chat._turns)
        assert (await a.read(normal)).status_code == 404
        assert (await a.read(reply - 1)).status_code == 404
        assert (await a.send(dict(a.body, client_id="different"))).status_code == 404
    finally:
        finish.set()


@pytest.mark.postgres_only
async def test_wrong_questions(asking):
    a = asking
    page = a.body["page"]
    for payload in [
        {"page": page},
        dict(a.body, text="/new"),
        dict(a.body, files=[]),
        dict(a.body, page=dict(page, title="caller")),
        dict(a.body, client_id="next:page:1"),
    ]:
        assert (await a.send(payload)).status_code == 400
    for bad in [True, "1", 0, 2]:
        assert (await a.send(dict(a.body, page=dict(page, version=bad)))).status_code == 404
    for text in ["\ntext", "end ", "/new", "/between", "/answer", "\u202dtext", "a" * 501]:
        assert (await a.send(dict(a.body, page=dict(page, text=text)))).status_code == 422
    no_ask = (await a.w.send(dedup_key="other"))["surface_id"]
    for sid in ["missing", no_ask]:
        assert (await a.send(dict(a.body, page=dict(page, surface=sid)))).status_code == 404
    assert (await a.send(headers={})).status_code == 403
    async with a.db.session() as s:
        row = await s.get(A2uiSurface, a.sid)
        row.kind = "app"
        await s.commit()
        assert (await a.send()).status_code == 404
        row.kind = "page"
        row.agent_id = "other"
        await s.commit()
        try:
            assert (await a.send()).status_code == 404
        finally:
            row.agent_id = a.w.st.agent_id
            await s.commit()
    assert not a.runner.calls


@pytest.mark.postgres_only
async def test_answer_filters(asking):
    a = asking
    reply = (await a.send()).json()["id"]
    await until(lambda: not a.chat._turns)
    async with a.db.session() as s:
        row = await s.get(ChatMessage, reply)
        for text, more in [("", True), ("**One**", True), ("x" * 12001, True), ("x" * 12000, False)]:
            row.parts = ([{"type": "text", "text": text}] if text else []) + (
                [{"type": "surface", "surface_id": "private"}] if len(text) < 100 else []
            )
            await s.commit()
            assert (await a.read(reply)).json() == {"status": "done", "text": text[:12000], "more": more}
        for status in ["failed", "stopped", "interrupted"]:
            row.status = status
            await s.commit()
            assert (await a.read(reply)).json() == {"status": status}
        row.agent_id = "not-ours"
        await s.commit()
        assert (await a.read(reply)).status_code == 404
        row.agent_id = a.w.st.agent_id
        await s.commit()
    for flag in ("companion_chat_enabled", "a2ui_page_cards_enabled"):
        setattr(a.w.st, flag, False)
        assert (await a.send()).status_code == 404
        assert (await a.read(reply)).status_code == 404
        setattr(a.w.st, flag, True)


@pytest.mark.postgres_only
async def test_page_question_from_phone_alerts_the_same_device(asking, monkeypatch):
    a = asking
    phone = {DEVICE_TOKEN_HEADER: DEVICE_TOKEN_PREFIX + "a" * 43}
    device = SimpleNamespace(id=uuid4(), chat_allowed=True)
    monkeypatch.setattr(a.guard, "_devices", SimpleNamespace(verify=AsyncMock(return_value=device)))
    notify = AsyncMock()
    a.chat._push = SimpleNamespace(notify_reply=notify)
    reply = (await a.send(headers=phone)).json()["id"]
    await until(lambda: notify.await_count)
    notify.assert_awaited_once_with(reply, "done", device.id)
    assert (await a.read(reply, phone)).json()["status"] == "done"


@pytest.mark.postgres_only
async def test_phone_loses_permission(asking, monkeypatch):
    a = asking
    phone = {DEVICE_TOKEN_HEADER: DEVICE_TOKEN_PREFIX + "a" * 43}
    device = SimpleNamespace(id=uuid4(), chat_allowed=True)
    denied = SimpleNamespace(id=device.id, chat_allowed=False)
    verify = AsyncMock(return_value=denied)
    monkeypatch.setattr(a.guard, "_devices", SimpleNamespace(verify=verify))
    assert (await a.send(headers=phone)).status_code == 403
    verify.side_effect = [device, denied]
    assert (await a.send(headers=phone)).status_code == 403
    assert not a.runner.calls
    verify.side_effect = [device, device, denied]
    assert (await a.send(headers=phone)).status_code == 403
    assert not a.runner.calls
    verify.side_effect = None
    reply = (await a.send()).json()["id"]
    await until(lambda: not a.chat._turns)
    verify.side_effect = [device, denied]
    assert (await a.read(reply, phone)).status_code == 403


@pytest.mark.postgres_only
async def test_suggested_publish_does_not_discard_live_data(world):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    w.service.page_sources = SimpleNamespace(resolve=AsyncMock(return_value={"tasks": []}))
    await w.send(data_sources=[{"key": "tasks", "source": "schedules"}])
    dispatcher = ToolDispatcher()
    register_page_tool(dispatcher, w.service, None)
    ctx = ExecutionContext(kind="interactive", suggested_step=True)
    text, error = await dispatcher.dispatch("publish_page", ARGS, context=ctx)
    assert error and "cannot add or replace" in text
    _, error = await dispatcher.dispatch("publish_page", dict(ARGS, dedup_key="fresh"), context=ctx)
    assert not error
