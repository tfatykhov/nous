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
from test_owner_chat import FakeRunner, ev, make_settings, until
from test_owner_chat_phone import OWNER, PROXY, FakeDevices, phone

from nous.api import chat_voice, owner_chat
from nous.api.chat_spoken import pieces, spoken
from nous.api.owner_chat import OwnerChat, build_owner_chat_routes
from nous.api.owner_guard import OwnerGuard
from nous.security.credential_cipher import aad_fields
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
        keep=False,
        connections=0,
        chat=chat,
    )

    async def answer(reader, writer):
        state.connections += 1
        try:
            while True:
                await respond(reader, writer)
                if not state.keep or state.slow or state.cut:
                    break
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            closed.set()

    async def respond(reader, writer):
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
        elif not state.cut:
            writer.write(data[1:])
            await writer.drain()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    host = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    monkeypatch.setattr(chat_voice, "SPEAK", host + "/v1/speak")
    monkeypatch.setattr(chat_voice, "FLUX_SPEAK", host + "/v2/speak")

    async def message(parts, **kw):
        async with db.session() as session:
            values = {"role": "assistant", "status": "done", "agent_id": settings.agent_id, "origin": "companion"}
            row = ChatMessage(**(values | kw), parts=parts)
            session.add(row)
            await session.commit()
            return row.id

    async with server, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        state.client, state.message = client, message
        try:
            yield state
        finally:
            await chat.voice.close()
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
        assert r.headers["cache-control"] == "no-store, no-transform"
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


@pytest.mark.parametrize("case", SPOKEN, ids=[c["name"] for c in SPOKEN])
def test_live_cuts_are_prefixes_of_final_cuts(case):
    final = pieces(case["parts"])
    for i, part in enumerate(case["parts"]):
        if part["type"] == "text":
            for end in range(len(part["text"]) + 1):
                prefix = [*case["parts"][:i], dict(part, text=part["text"][:end])]
                live = pieces(prefix, growing=True)
                assert owner_chat.ready(prefix) == bool(live)
                assert live == final[: len(live)]


@pytest.mark.parametrize(
    "tail",
    [
        "Here is a [label. More](https://not-finished",
        "An inline " + "\x60" + "hidden. More",
        "| Header. More |",
        "| Header | Other |\n|----|----|\n| row | row |\n",
        "~~~text\nNot ready. More\n~~~",
        "~~~py\nDo not read. More\n",
        "The cost is 2.3",
        "1. ",
    ],
)
def test_unstable_tail_does_not_escape(tail):
    assert pieces([{"type": "text", "text": "First.\n" + tail}], growing=True) == ["First."]


@pytest.mark.parametrize(
    ("text", "final"),
    [
        ("### 1. Setup\n\nInstall it. Run it.", ["1. Setup", "Install it.", "Run it."]),
        ("**2. Results**\nAll fine.", ["2. Results", "All fine."]),
        ("![icon](https://example.org/a.png) Status is fine.", ["icon Status is fine."]),
    ],
)
def test_a_heading_number_stays_with_its_title_while_growing(text, final):
    assert pieces([{"type": "text", "text": text}]) == final
    for end in range(len(text) + 1):
        live = pieces([{"type": "text", "text": text[:end]}], growing=True)
        assert live == final[: len(live)]


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        ("Item | Cost\n---|---\napple | 2\n\nDone.", ["Table on screen.", "Done."]),
        ("a | b is valid.", ["a | b is valid."]),
    ],
)
def test_late_pipe_does_not_take_back_a_sentence(tail, expected):
    text = "Here are prices. " + tail
    final = ["Here are prices.", *expected]
    previous = []
    for end in range(len(text) + 1):
        live = pieces([{"type": "text", "text": text[:end]}], growing=True)
        assert previous == live[: len(previous)]
        assert live == final[: len(live)]
        previous = live
    assert pieces([{"type": "text", "text": text}]) == final


@pytest.mark.parametrize("status", ["done", "stopped", "failed", "interrupted"])
async def test_waits_for_a_sentence_and_continues_into_the_same_saved_reply(voice, status):
    v = voice
    await save(v, provider="deepgram", key=KEY)
    turn = await v.chat._begin("companion", "Question")

    async def piece(index):
        return await v.client.post(PATH, json={"reply_id": turn.id, "piece": index}, headers=OWNER)

    async def ready():
        page = (await v.client.get("/conversation/messages", headers=OWNER)).json()
        message = page["messages"][-1]
        assert message["id"] == turn.id
        return message.get("voice_ready", False)

    turn.parts.append({"type": "text", "text": "Never.", "hidden": True})
    # Hidden parts are never used as the destination of a real text delta.
    turn.parts.append({"type": "text", "text": ""})
    await v.chat._take(turn, ev("thinking_start", "Thinking. "))
    await v.chat._take(turn, ev("text_delta", "Check"))
    assert not await ready()
    call = asyncio.create_task(piece(0))
    await until(lambda: bool(v.chat.voice.active))
    assert not v.seen and not call.done()
    await v.chat._take(turn, ev("text_delta", " this. I will look"))
    assert await ready()
    first = await asyncio.wait_for(call, 3)
    assert first.content == b"mp3" and first.headers["x-voice-pieces"] == "-1"
    await v.chat._take(turn, ev("tool_start", tool="search"))
    assert (await piece(1)).content == b"mp3"
    await v.chat._take(turn, ev("tool_end", tool="search"))
    await v.chat._take(turn, ev("next_steps", "Private suggestion."))
    await v.chat._take(turn, ev("text_delta", "Last words"))
    path = f"{PATH}/{turn.id}/pieces"
    prefix = ["Check this.", "I will look"]
    assert (await v.client.get(path, headers=OWNER)).json() == {"pieces": prefix, "running": True}
    call = asyncio.create_task(piece(2))
    await until(lambda: bool(v.chat.voice.active))
    await v.chat.finish(turn, status)
    last = await asyncio.wait_for(call, 3)
    assert last.content == b"mp3" and last.headers["x-voice-pieces"] == "3"
    assert (await piece(3)).status_code == 204
    assert (await piece(4)).status_code == 400
    final = [*prefix, "Last words"]
    assert [item[2]["text"] for item in v.seen] == final
    assert (await v.client.get(path, headers=OWNER)).json() == {"pieces": final}
    assert (await v.client.get(PATH, headers=OWNER)).json()["used_today"] == sum(map(len, final))


async def test_live_timeout_stop_and_lost_permission_cost_nothing(voice, monkeypatch):
    v = voice
    await save(v, provider="deepgram", key=KEY)
    turn = await v.chat._begin("companion", "Question")
    device = v.devices.add(allowed=True)

    async def ask():
        return await v.client.post(PATH, headers=phone(), json={"reply_id": turn.id})

    monkeypatch.setattr(owner_chat, "WAIT_SECONDS", 0.01)
    pending = await ask()
    assert pending.status_code == 202 and not pending.content
    monkeypatch.setattr(owner_chat, "WAIT_SECONDS", 20)
    call = asyncio.create_task(ask())
    await until(lambda: bool(v.chat.voice.active))
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert not v.chat.voice.active
    call = asyncio.create_task(ask())
    await until(lambda: bool(v.chat.voice.active))
    await v.devices.set_chat_allowed(device.id, False)
    await v.chat._take(turn, ev("text_delta", "Private. "))
    assert (await asyncio.wait_for(call, 3)).status_code == 403
    await v.chat.finish(turn, "done")
    assert not v.seen
    assert (await v.client.get(PATH, headers=OWNER)).json()["used_today"] == 0


async def test_switching_chat_off_while_waiting_stops_speech(voice):
    v = voice
    await save(v, provider="deepgram", key=KEY)
    turn = await v.chat._begin("companion", "Question")
    call = asyncio.create_task(v.client.post(PATH, json={"reply_id": turn.id}, headers=OWNER))
    await until(lambda: bool(v.chat.voice.active))
    v.settings.companion_chat_enabled = False
    await v.chat._take(turn, ev("text_delta", "Too late. "))
    assert (await asyncio.wait_for(call, 3)).status_code == 404
    assert not v.seen
    await v.chat.finish(turn, "done")


async def test_stop_at_end_without_a_tail_returns_no_extra_piece(voice):
    v = voice
    await save(v, provider="deepgram", key=KEY)
    turn = await v.chat._begin("companion", "Question")
    await v.chat._take(turn, ev("text_delta", "Only this. "))
    result = await v.client.post(PATH, json={"reply_id": turn.id}, headers=OWNER)
    assert result.content == b"mp3"
    call = asyncio.create_task(v.client.post(PATH, json={"reply_id": turn.id, "piece": 1}, headers=OWNER))
    await until(lambda: bool(v.chat.voice.active))
    await v.chat.finish(turn, "stopped")
    assert (await asyncio.wait_for(call, 3)).status_code == 204 and len(v.seen) == 1


async def test_reuses_the_connection_but_not_the_credential_and_closes_on_shutdown(voice):
    v = voice
    v.keep = True
    await save(v, provider="deepgram", key=KEY)
    reply = await v.message([{"type": "text", "text": "First. Second."}])
    for index in (0, 1):
        if index:
            await save(v, key="replacement-for-test")
        result = await v.client.post(PATH, headers=OWNER, json={"reply_id": reply, "piece": index})
        assert result.content == b"mp3"
    assert v.connections == 1 and [item[3] for item in v.seen] == [True, False]
    assert "authorization" not in v.chat.voice._client.headers
    assert not v.closed.is_set()
    await v.chat.close()
    await asyncio.wait_for(v.closed.wait(), 2)
    assert v.chat.voice._client.is_closed


async def test_idle_peer_close_reconnects_without_replaying_or_charging_twice(voice):
    v = voice
    await save(v, provider="deepgram", key=KEY)
    reply = await v.message([{"type": "text", "text": "First. Second."}])
    for index in (0, 1):
        result = await v.client.post(PATH, headers=OWNER, json={"reply_id": reply, "piece": index})
        assert result.content == b"mp3"
        await asyncio.wait_for(v.closed.wait(), 2)
        v.closed.clear()
    assert v.connections == 2
    assert [item[2]["text"] for item in v.seen] == ["First.", "Second."]
    assert (await v.client.get(PATH, headers=OWNER)).json()["used_today"] == len("First.Second.")


async def test_stop_during_reuse_discards_only_that_connection(voice):
    v = voice
    await save(v, key=KEY)
    v.keep = True

    async def play():
        return await v.client.post(PATH, headers=OWNER, json={"preview": True})

    assert (await play()).content == b"mp3"
    v.entered.clear()
    v.slow = True
    call = asyncio.create_task(play())
    await asyncio.wait_for(v.entered.wait(), 2)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await asyncio.wait_for(v.closed.wait(), 2)
    assert v.connections == 1
    v.slow = False
    assert (await play()).content == b"mp3"
    assert v.connections == 2 and len(v.seen) == 3


async def test_page_only_looks_for_a_first_piece_when_cloud_is_available(voice, monkeypatch):
    v = voice
    turn = await v.chat._begin("companion", "Question")
    turn.write("First. Second. Third. ")
    calls = []
    original = owner_chat.ready

    def check(parts):
        calls.append(True)
        return original(parts)

    monkeypatch.setattr(owner_chat, "ready", check)
    monkeypatch.setattr(owner_chat, "pieces", lambda *a, **kw: pytest.fail("built all pieces"))

    async def ready():
        return (await v.chat.page())["messages"][-1].get("voice_ready", False)

    assert not await ready()
    await save(v, provider="device", key=KEY)
    assert not await ready()
    await save(v, provider="deepgram", daily_limit=0)
    assert not await ready()
    await save(v, daily_limit=100, key=None)
    assert not await ready()
    assert not calls
    await save(v, key=KEY)
    assert await ready() and len(calls) == 1
    await v.chat.finish(turn, "done")
    assert not await ready() and len(calls) == 1


def test_readiness_stops_as_soon_as_prose_is_ready(monkeypatch):
    from nous.api import chat_spoken

    clean = chat_spoken._clean

    def checked(words):
        assert "Unneeded" not in words
        return clean(words)

    monkeypatch.setattr(chat_spoken, "_clean", checked)
    assert chat_spoken.ready([{"type": "text", "text": "First. Unneeded. More. "}])
    assert chat_spoken.ready([{"type": "text", "text": "First. Unneeded. A | B"}])
    assert chat_spoken.ready([{"type": "text", "text": "Code on screen. Now read this. "}])
    assert chat_spoken.ready([{"type": "text", "text": "First.\nUnneeded.\n"}])
    assert not chat_spoken.ready([{"type": "chart"}, {"type": "text", "text": "### 1. Setup"}])


async def test_model_switch_keeps_a_key_sealed_for_the_original_address(voice, db):
    v = voice
    agent = v.settings.agent_id
    fields = aad_fields(agent, "read-aloud", "https://api.deepgram.com/v1/speak", "deepgram")
    key_id, nonce, ciphertext = v.chat.voice.keys.box().seal(fields, KEY.encode())
    async with db.session() as session:
        session.add(
            ReadAloud(
                agent_id=agent,
                provider="deepgram",
                voice="aura-2-orion-en",
                key_id=key_id,
                nonce=nonce,
                ciphertext=ciphertext,
            )
        )
        await session.commit()
    settings = (await v.client.get(PATH, headers=OWNER)).json()
    assert settings["usable"] and settings["voice"] == "aura-2-orion-en"
    assert len(settings["voices"]) == 21
    for item in settings["voices"]:
        assert item["id"] == f"{item['model']}-{item['name'].lower()}-en"
    reply = await v.message([{"type": "text", "text": "Hello."}])
    for name in ["aura-2-orion-en", "flux-sienna-en", "flux-other-en", "aura-2-new-en"]:
        if name != settings["voice"]:
            changed = await save(v, voice=name)
            assert changed["usable"]
            assert changed == (await v.client.get(PATH, headers=PROXY)).json()
            assert sum(item["id"] == name for item in changed["voices"]) == 1
            if name == "flux-other-en":
                assert changed["voices"][-1] == {"id": name, "model": "flux", "name": "Other"}
        result = await v.client.post(PATH, json={"reply_id": reply}, headers=OWNER)
        assert result.content == b"mp3"
        method, url, body, authorized = v.seen[-1]
        assert authorized and method == "POST" and body == {"text": "Hello."}
        assert url.path == ("/v2/speak" if name.startswith("flux-") else "/v1/speak")
        assert parse_qs(url.query) == {"model": [name], "mip_opt_out": ["true"], "encoding": ["mp3"]}
    async with db.session() as session:
        row = await session.get(ReadAloud, agent)
        assert (row.key_id, row.nonce, row.ciphertext) == (key_id, nonce, ciphertext)


async def test_custom_voice_validation_and_unknown_preview(voice):
    v = voice
    await save(v, provider="deepgram", key=KEY)
    for invalid in ("flux-a1-en", "aura-2--en", "flux-a-fr", "Flux-test-en", "flux-a-en\n", "flux-a-en?x", 3, None):
        assert (await v.client.patch(SAVE, headers=OWNER, json={"voice": invalid})).status_code == 400
        result = await v.client.post(PATH, headers=OWNER, json={"preview": True, "voice": invalid})
        assert result.json()["error"]["code"] == "BAD_VOICE_REQUEST"
    assert not v.seen
    v.status = 400
    result = await v.client.post(PATH, headers=OWNER, json={"preview": True, "voice": "flux-unknown-en"})
    assert result.json()["error"]["code"] == "VOICE_UNKNOWN"
    assert "does not recognize" in result.text and KEY not in result.text
    assert v.seen[0][1].path == "/v2/speak" and v.seen[0][2] == {"text": chat_voice.SAMPLE}
    current = (await v.client.get(PATH, headers=OWNER)).json()
    assert current["used_today"] == 0 and current["voice"] == "aura-2-thalia-en"
