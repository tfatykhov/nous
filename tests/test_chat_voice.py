"""Read aloud with a local HTTP stand-in. No outside requests or provider credentials."""

import asyncio
import base64
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import delete
from starlette.applications import Starlette
from test_owner_chat import FakeRunner, make_settings
from test_owner_chat_phone import OWNER, PROXY, FakeDevices, phone

from nous.api import chat_voice
from nous.api.chat_spoken import spoken
from nous.api.owner_chat import OwnerChat, build_owner_chat_routes
from nous.api.owner_guard import OwnerGuard
from nous.storage.models import ChatMessage, ReadAloud

PATH = "/conversation/voice"
SAVE = "/settings/read-aloud"
KEY = "synthetic-credential-for-test"
SPOKEN = json.loads((Path(__file__).parent / "fixtures/chat/spoken.json").read_text())


@pytest.mark.parametrize("case", SPOKEN, ids=[c["name"] for c in SPOKEN])
def test_the_same_words_as_both_clients(case):
    assert spoken(case["parts"]) == case["spoken"]


@pytest.fixture
async def voice(db, tmp_path, monkeypatch):
    host = tmp_path / "host"
    host.write_bytes(base64.b64encode(bytes(range(32))))
    settings = make_settings(
        mcp_client_key_file=str(host), autonomy_settings_enabled=True, settings_overrides_ignored=False
    )
    devices = FakeDevices()
    guard = OwnerGuard(settings, devices=devices)
    chat = OwnerChat(database=db, settings=settings, runner=FakeRunner(), guard=guard)
    store = SimpleNamespace(loaded=True)
    app = Starlette(routes=build_owner_chat_routes(chat, guard, store))
    seen, entered, closed = [], asyncio.Event(), asyncio.Event()
    state = SimpleNamespace(
        settings=settings,
        store=store,
        devices=devices,
        seen=seen,
        status=200,
        entered=entered,
        closed=closed,
        slow=False,
        cut=False,
        chat=chat,
    )

    async def answer(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        method, url, _ = head.splitlines()[0].split()
        size = int(next(h.split(":")[1] for h in head.splitlines() if h.lower().startswith("content-length:")))
        body = json.loads(await reader.readexactly(size))
        seen.append((method, urlsplit(url), body, f"Authorization: Token {KEY}" in head))
        entered.set()
        data = b"mp3" if state.status == 200 else KEY.encode()
        writer.write(
            f"HTTP/1.1 {state.status} Reply\r\nContent-Type: audio/mpeg\r\nContent-Length: {len(data)}\r\n\r\n".encode()
        )
        writer.write(data[:1])
        await writer.drain()
        if state.slow:
            await reader.read()
            closed.set()
        elif not state.cut:
            writer.write(data[1:])
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    monkeypatch.setattr(chat_voice, "SPEAK", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/speak")

    async def message(parts, **kw):
        async with db.session() as session:
            values = {"role": "assistant", "status": "done", "agent_id": settings.agent_id, "origin": "companion"}
            row = ChatMessage(**(values | kw), parts=parts)
            session.add(row)
            await session.commit()
            return row.id

    async with server, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        state.client, state.message = client, message
        yield state
    async with db.session() as session:
        for model in (ReadAloud, ChatMessage):
            await session.execute(delete(model).where(model.agent_id == settings.agent_id))
        await session.commit()


async def save(v, **changes):
    result = await v.client.patch(SAVE, json=changes, headers=PROXY)
    assert result.status_code == 200 and KEY not in result.text
    return result.json()


async def test_only_owner_settings_can_change_key_and_limit(voice, db, caplog):
    v = voice
    caplog.set_level(logging.DEBUG)
    assert (await v.client.get(PATH, headers=OWNER)).json()["provider"] == "device"
    v.devices.add(allowed=True)
    body = {"key": KEY, "daily_limit": -1}
    assert (await v.client.patch(SAVE, json=body, headers=phone())).status_code == 403
    for field in ("autonomy_settings_enabled", "settings_overrides_ignored"):
        old = getattr(v.settings, field)
        setattr(v.settings, field, not old)
        assert (await v.client.patch(SAVE, json=body, headers=OWNER)).status_code == 503
        setattr(v.settings, field, old)
    for invalid in [body, {"daily_limit": True}, {"daily_limit": 1_000_001}, {"voice": KEY}, {"provider": KEY}]:
        result = await v.client.patch(SAVE, json=invalid, headers=PROXY)
        assert result.status_code == 400 and KEY not in result.text
    assert not (await v.client.get(PATH, headers=phone())).json()["key_stored"]
    assert (await save(v, key=KEY, provider="deepgram"))["usable"]
    async with db.session() as session:
        row = await session.get(ReadAloud, v.settings.agent_id)
        assert KEY.encode() not in row.ciphertext
    assert KEY not in (await v.client.get(PATH, headers=phone())).text
    assert (await save(v, key=None))["key_stored"] is False
    assert KEY not in caplog.text


async def test_chat_permission_and_visible_finished_replies_only(voice):
    v = voice
    device = v.devices.add()
    await save(v, provider="deepgram", key=KEY)
    parts = [
        {"type": "text", "text": "Visible."},
        {"type": "text", "text": "Hidden", "hidden": True},
        {"type": "file", "name": "Hidden"},
        {"type": "thinking", "text": "Hidden"},
    ]
    reply = await v.message(parts)
    for path in [PATH, f"{PATH}/{reply}/pieces"]:
        assert (await v.client.get(path, headers=phone())).status_code == 403
    assert (await v.client.post(PATH, headers=phone(), json={"reply_id": reply})).status_code == 403
    await v.devices.set_chat_allowed(device.id, True)
    for invalid in ({"role": "user"}, {"status": "running"}, {"status": "deleted"}, {"agent_id": "other"}):
        bad = await v.message(parts, **invalid)
        assert (await v.client.post(PATH, headers=phone(), json={"reply_id": bad})).status_code == 404
        assert (await v.client.get(f"{PATH}/{bad}/pieces", headers=phone())).status_code == 404
    for invalid in (
        {"text": "Hi"},
        {"preview": True, "text": "Hi"},
        {"reply_id": reply, "piece": -1},
        {"reply_id": reply, "voice": "other"},
        {"reply_id": reply, "voice": None},
        {"reply_id": True},
        {"reply_id": reply, "piece": True},
    ):
        assert (await v.client.post(PATH, headers=phone(), json=invalid)).status_code == 400
    assert not v.seen
    assert (await v.client.get(f"{PATH}/{reply}/pieces", headers=phone())).json() == {"pieces": ["Visible."]}
    assert (await v.client.post(PATH, headers=phone(), json={"reply_id": reply})).content == b"mp3"
    assert v.seen[0][2] == {"text": "Visible."}


async def test_pieces_are_complete_in_order_and_every_request_opts_out(voice, caplog):
    v = voice
    words = " ".join(f"Line {i} has a few words." for i in range(120))
    parts = [{"type": "text", "text": words}]
    reply = await v.message(parts)
    assert (await v.client.post(PATH, headers=OWNER, json={"reply_id": reply})).status_code == 409
    await save(v, provider="deepgram", key=KEY)
    expected = (await v.client.get(f"{PATH}/{reply}/pieces", headers=OWNER)).json()["pieces"]
    assert " ".join(expected) == words and len(expected[0]) <= 160 and max(map(len, expected)) <= 500
    for i in range(len(expected)):
        r = await v.client.post(PATH, headers=OWNER, json={"reply_id": reply, "piece": i})
        assert r.content == b"mp3" and int(r.headers["x-voice-pieces"]) == len(expected)
        assert r.headers["content-type"] == "audio/mpeg" and r.headers["content-length"] == "3"
        assert r.headers["cache-control"] == "no-store"
    sample = await v.client.post(PATH, headers=OWNER, json={"preview": True, "voice": "aura-2-apollo-en"})
    assert sample.headers["x-voice-pieces"] == "1"
    assert [item[2]["text"] for item in v.seen] == [*expected, chat_voice.SAMPLE]
    for method, url, body, authorized in v.seen:
        params = parse_qs(url.query)
        assert method == "POST" and url.path == "/v1/speak" and authorized
        assert params["mip_opt_out"] == ["true"] and params["encoding"] == ["mp3"]
    assert params["model"] == ["aura-2-apollo-en"]
    assert words[:50] not in caplog.text and KEY not in caplog.text


async def test_daily_limit_serializes_devices_and_resets_at_midnight(voice, db):
    v = voice
    await save(v, key=KEY, daily_limit=len(chat_voice.SAMPLE))

    async def sample():
        return await v.client.post(PATH, headers=PROXY, json={"preview": True})

    results = await asyncio.gather(sample(), sample())
    assert sorted(r.status_code for r in results) == [200, 429]
    assert len(v.seen) == 1
    async with db.session() as s:
        row = await s.get(ReadAloud, v.settings.agent_id)
        assert row.used_chars == len(chat_voice.SAMPLE)
        row.used_day = datetime.now(UTC).date() - timedelta(days=1)
        await s.commit()
    assert (await sample()).status_code == 200


@pytest.mark.parametrize(
    ("status", "code"), [(401, "VOICE_KEY_REFUSED"), (402, "VOICE_NO_CREDIT"), (503, "VOICE_UNAVAILABLE")]
)
async def test_refusal_is_private_and_refunded(voice, status, code, caplog):
    v = voice
    v.status = status
    await save(v, key=KEY)
    result = await v.client.post(PATH, headers=OWNER, json={"preview": True})
    assert result.json()["error"]["code"] == code
    assert KEY not in result.text and KEY not in caplog.text
    assert (await v.client.get(PATH, headers=OWNER)).json()["used_today"] == 0


async def test_truncated_audio_is_not_delivered_or_refunded(voice):
    v = voice
    v.cut = True
    await save(v, key=KEY)
    result = await v.client.post(PATH, headers=OWNER, json={"preview": True})
    assert result.json()["error"]["code"] == "VOICE_UNAVAILABLE"
    assert (await v.client.get(PATH, headers=OWNER)).json()["used_today"] == len(chat_voice.SAMPLE)


async def test_stop_closes_the_outgoing_request_and_keeps_the_charge(voice):
    v = voice
    await save(v, key=KEY)
    v.slow = True
    call = asyncio.create_task(v.client.post(PATH, headers=OWNER, json={"preview": True}))
    await asyncio.wait_for(v.entered.wait(), 4)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await asyncio.wait_for(v.closed.wait(), 3)
    assert len(v.seen) == 1 and not v.chat.voice.active
    assert (await v.client.get(PATH, headers=OWNER)).json()["used_today"] == len(chat_voice.SAMPLE)
