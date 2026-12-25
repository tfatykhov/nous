"""F127: a paired phone and the owner's chat. A phone may use the /conversation routes only when the owner has
allowed it (``chat_allowed``): off by default, set only by the owner's or the proxy's secret, ended at once when taken
back. Real ``OwnerChat`` and routes over the shared test database; the device store is a stand-in, except in the last
tests, which use the real one."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from starlette.applications import Starlette
from test_owner_chat import (
    OWNER_SECRET,
    PROXY_SECRET,
    CountingDb,
    FakeRunner,
    blocked_on,
    card,
    make_settings,
    until,
)

from nous.api import owner_chat
from nous.api.companion_devices import Device, DeviceStore, PairingDesk, build_device_routes
from nous.api.owner_chat import OwnerChat, build_owner_chat_routes
from nous.api.owner_guard import DEVICE_TOKEN_HEADER, OwnerGuard
from nous.storage.models import A2uiDevice

JSON = "application/json"
OWNER = {"X-Nous-Owner-Secret": OWNER_SECRET, "content-type": JSON}
PROXY = {"X-Nous-Proxy-Secret": PROXY_SECRET, "content-type": JSON}
TOKEN = "nd1_" + "A" * 43
OTHER_TOKEN = "nd1_" + "B" * 43


class FakeDevices:
    """The device store as the guard and the routes use it: tokens to devices, counting each lookup."""

    def __init__(self) -> None:
        self.by_token: dict[str, Device] = {}
        self.lookups = 0
        self.error: Exception | None = None
        self.hooks: list = []

    def add(self, token: str = TOKEN, *, allowed: bool = False) -> Device:
        device = Device(id=uuid.uuid4(), name="Pixel", installation_id="inst", chat_allowed=allowed)
        self.by_token[token] = device
        return device

    async def verify(self, token: str) -> Device | None:
        self.lookups += 1
        if self.error is not None:
            raise self.error
        return self.by_token.get(token)

    async def set_chat_allowed(self, device_id: object, allowed: bool) -> str | None:
        for token, device in self.by_token.items():
            if str(device.id) == str(device_id):
                self.by_token[token] = replace(device, chat_allowed=allowed)
                return device.name
        return None

    async def revoke(self, device: Device) -> None:
        self.by_token = {t: d for t, d in self.by_token.items() if d.id != device.id}
        for hook in self.hooks:
            await hook(device)


@pytest.fixture
async def world(db):
    settings, runner, devices = make_settings(), FakeRunner(), FakeDevices()
    counting = CountingDb(db)
    guard = OwnerGuard(settings, devices=devices)
    surfaces = SimpleNamespace(push_listeners=[], close_listeners=[])
    chat = OwnerChat(database=counting, settings=settings, runner=runner, guard=guard, surfaces=surfaces)
    routes = build_owner_chat_routes(chat, guard) + build_device_routes(
        store=devices, desk=PairingDesk(), guard=guard, settings=settings, on_chat_denied=chat.device_denied
    )
    devices.hooks.append(chat.device_denied)
    app = Starlette(routes=routes)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nous", timeout=10)
    yield SimpleNamespace(chat=chat, runner=runner, devices=devices, settings=settings, client=client, db=counting)
    await client.aclose()
    for turn in list(chat._turns.values()):
        if turn.task:
            turn.task.cancel()
    await asyncio.gather(*(t.task for t in chat._turns.values() if t.task), return_exceptions=True)


def phone(token: str = TOKEN) -> dict[str, str]:
    return {DEVICE_TOKEN_HEADER: token, "content-type": JSON}


ROUTES = [
    ("GET", "/updates", None),
    ("GET", "/updates/1", None),
    ("POST", "/updates/read", {"ids": [1]}),
    ("GET", "/conversation/files/00000000-0000-4000-8000-000000000001", None),
    ("GET", "/conversation/views/0123456789ab/1", None),
    ("GET", "/conversation/earlier?tz=UTC", None),
    ("GET", "/conversation/days?tz=UTC&month=2026-03", None),
    ("GET", "/conversation/messages?session=unknown", None),
    ("GET", "/conversation/messages", None),
    ("POST", "/conversation/files", {"text": "hello"}),
    ("POST", "/conversation/search", {"q": "hello"}),
    ("POST", "/conversation/messages", {"text": "hello"}),
    ("POST", "/conversation/messages/5/stop", {}),
    ("POST", "/conversation/new", {}),
]


def code_of(response: httpx.Response) -> str:
    error = response.json()["error"]
    return error["code"] if isinstance(error, dict) else error


async def call(world, method: str, path: str, body, headers: dict[str, str]) -> httpx.Response:
    return await world.client.request(
        method, path, headers=headers, **({"content": json.dumps(body).encode()} if body is not None else {})
    )


# ---- without the permission ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("chat_on", [True, False])
@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
async def test_a_phone_without_the_permission_gets_a_403_of_its_own_and_nothing_happens(
    world, method, path, body, chat_on, caplog
) -> None:
    """The same answer with the chat switched on and off."""
    world.settings.companion_chat_enabled = chat_on
    world.devices.add()
    with caplog.at_level(logging.INFO):
        response = await call(world, method, path, body, phone())
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "DEVICE_CHAT_NOT_ALLOWED"
    assert response.json()["error"]["message"] == (
        "In the dashboard, open Integrations, scroll to Devices and switch on Chat with Nous for this device."
    )
    assert world.runner.calls == [] and await rows_of(world) == []
    assert TOKEN not in caplog.text and "device " in caplog.text  # the device's id is logged, never its token


async def rows_of(world):
    async with world.db.inner.session() as s:
        from nous.storage.models import ChatMessage

        found = await s.execute(select(ChatMessage).where(ChatMessage.agent_id == world.settings.agent_id))
        return list(found.scalars())


async def test_each_refusal_has_its_own_code(world) -> None:
    world.devices.add(TOKEN, allowed=False)
    unknown = await call(world, "GET", "/conversation/messages", None, phone(OTHER_TOKEN))
    malformed = await call(world, "GET", "/conversation/messages", None, phone("nd1_short"))
    none = await call(world, "GET", "/conversation/messages", None, {})
    wrong = await call(world, "GET", "/conversation/messages", None, {"X-Nous-Owner-Secret": "nope", **phone()})
    assert [r.status_code for r in (unknown, malformed, none, wrong)] == [403] * 4
    assert unknown.json()["error"]["code"] == malformed.json()["error"]["code"] == "DEVICE_TOKEN_REJECTED"
    assert none.json() == wrong.json()
    assert none.json()["error"]["code"] == "OWNER_PROOF_REQUIRED"


async def test_a_database_fault_while_checking_is_a_503_not_a_403(world) -> None:
    world.devices.add(allowed=True)
    world.devices.error = ConnectionError("down")
    for method, path, body in ROUTES:
        response = await call(world, method, path, body, phone())
        assert response.status_code == 503, path
        assert response.json()["error"]["code"] == "PROOF_NOT_CHECKED"
        assert response.json()["error"]["message"] == "Nous could not check this device. Try again."
        assert "retry-after" not in response.headers
    assert world.runner.calls == []
    world.devices.error = None
    assert (await call(world, "GET", "/conversation/messages", None, phone())).status_code == 200


# ---- with it ---------------------------------------------------------------------------------------------------------


async def test_an_allowed_phone_reads_sends_stops_and_starts_anew(world) -> None:
    world.devices.add(allowed=True)
    sent = await call(world, "POST", "/conversation/messages", {"text": "hi", "client_id": "c1"}, phone())
    assert sent.status_code == 202
    await settled_(world)
    page = (await call(world, "GET", "/conversation/messages", None, phone())).json()
    assert [(m["role"], m["origin"]) for m in page["messages"]] == [("user", "phone"), ("assistant", "phone")]
    stop = await call(world, "POST", f"/conversation/messages/{sent.json()['id']}/stop", {}, phone())
    assert stop.status_code == 200
    assert (await call(world, "POST", "/conversation/new", {}, phone())).status_code == 202
    last = (await call(world, "GET", "/conversation/messages", None, phone())).json()["messages"][-1]
    assert (last["role"], last["origin"]) == ("new", "phone")
    old = await call(world, "GET", "/conversation/earlier?tz=UTC", None, phone())
    assert old.json()["conversations"][0]["session"] == page["messages"][0]["session"]


async def settled_(world) -> None:
    await until(lambda: not world.chat._turns)


async def test_an_allowed_phone_sees_the_open_cards_and_repeats_a_new_chat_safely(world) -> None:
    world.devices.add(allowed=True)
    shown = f"{world.settings.agent_id}-card"
    async with world.db.inner.session() as s:
        s.add(card(SimpleNamespace(agent=world.settings.agent_id), shown, "live"))
        await s.commit()
    await call(world, "POST", "/conversation/messages", {"text": "hi", "client_id": "m1"}, phone())
    await settled_(world)
    for _ in range(2):
        again = await call(world, "POST", "/conversation/new", {"client_id": "n1"}, phone())
        assert (again.status_code, again.json()) == (202, {"ok": True})
    used = await call(world, "POST", "/conversation/new", {"client_id": "m1"}, phone())
    assert (used.status_code, code_of(used)) == (400, "BAD_REQUEST")
    page = (await call(world, "GET", "/conversation/messages", None, phone())).json()
    assert page["open_surfaces"] == [shown]
    assert [(m["client_id"], m["origin"]) for m in page["messages"] if m["role"] == "new"] == [("n1", "phone")]


async def test_a_phone_turn_runs_with_exactly_the_rights_of_the_owners_own(world) -> None:
    world.devices.add(allowed=True)
    await call(world, "POST", "/conversation/messages", {"text": "one"}, PROXY)
    await settled_(world)
    await call(world, "POST", "/conversation/messages", {"text": "two"}, phone())
    await settled_(world)
    (_, _, owners), (_, _, phones) = world.runner.calls

    # The card quota belongs to a single turn. Compare each bound executor's code and schema.
    def tools(options):
        return {key: (schema, handler.__code__) for key, (schema, handler) in options["extra_tools"].items()}

    assert tools(owners) == tools(phones)
    assert {**owners, "extra_tools": None} == {**phones, "extra_tools": None}
    assert owners["platform"] == "companion"
    assert world.runner.calls[0][0] == world.runner.calls[1][0]  # one conversation


async def test_the_chat_switched_off_answers_404_to_an_allowed_phone(world) -> None:
    world.settings.companion_chat_enabled = False
    world.devices.add(allowed=True)
    response = await call(world, "GET", "/conversation/messages", None, phone())
    assert (response.status_code, code_of(response)) == (404, "CHAT_OFF")


async def test_a_phone_counts_in_the_limit_of_four_waiting_replies(world) -> None:
    world.devices.add(allowed=True)
    gate = asyncio.Event()
    world.runner.script = blocked_on(gate)
    for i in range(owner_chat.WAITING_MAX):
        assert (await call(world, "POST", "/conversation/messages", {"text": f"m{i}"}, phone())).status_code == 202
    full = await call(world, "POST", "/conversation/messages", {"text": "more"}, PROXY)
    assert (full.status_code, code_of(full)) == (429, "BUSY")
    gate.set()


async def test_lookups_a_read_costs(world) -> None:
    world.devices.add(allowed=True)
    page = (await call(world, "GET", "/conversation/messages", None, phone())).json()
    assert world.devices.lookups == 1  # the check; a read that does not wait is not checked again
    await call(world, "GET", "/conversation/messages", None, PROXY)
    await call(world, "GET", "/conversation/messages", None, OWNER)
    assert world.devices.lookups == 1  # the owner's and the proxy's reads look no device up
    waiting = asyncio.create_task(
        call(world, "GET", f"/conversation/messages?after=0&seen={page['rev']}", None, phone())
    )
    await asyncio.sleep(0.2)
    await world.chat.send("x", None)  # a change ends the wait
    assert (await waiting).status_code == 200
    assert world.devices.lookups == 4  # the check, one after the wait and one after the pause


# ---- taken back --------------------------------------------------------------------------------------------------


async def waiting_read(world, headers):
    page = (await call(world, "GET", "/conversation/messages", None, headers)).json()
    task = asyncio.create_task(call(world, "GET", f"/conversation/messages?after=0&seen={page['rev']}", None, headers))
    await asyncio.sleep(0.2)
    assert not task.done()  # it waits
    return task


async def test_a_permission_taken_back_ends_the_phones_waiting_read_at_once(world) -> None:
    device = world.devices.add(allowed=True)
    mine, owners = await waiting_read(world, phone()), await waiting_read(world, PROXY)
    taken = await call(world, "PUT", f"/a2ui/devices/{device.id}/chat", {"allowed": False}, PROXY)
    assert taken.status_code == 200 and taken.json() == {"id": str(device.id), "chat_allowed": False}
    answer = await asyncio.wait_for(mine, 3)
    assert (answer.status_code, answer.json()["error"]["code"]) == (403, "DEVICE_CHAT_NOT_ALLOWED")
    assert "messages" not in answer.json()
    # the owner's own read is woken too, and answers as it would at the end of its wait: nothing changed
    assert (await asyncio.wait_for(owners, 3)).json()["messages"] == []


async def test_a_revoked_phones_waiting_read_ends_with_the_token_rejected(world) -> None:
    device = world.devices.add(allowed=True)
    mine = await waiting_read(world, phone())
    await world.devices.revoke(device)
    answer = await asyncio.wait_for(mine, 3)
    assert (answer.status_code, answer.json()["error"]["code"]) == (403, "DEVICE_TOKEN_REJECTED")
    assert (await call(world, "GET", "/conversation/messages", None, phone())).json()["error"]["code"] == (
        "DEVICE_TOKEN_REJECTED"
    )


async def test_a_permission_taken_back_in_the_gather_pause_gives_no_messages(world) -> None:
    """A reply is being written: every read gathers for 0.3 s first, and is checked again after it."""
    device = world.devices.add(allowed=True)
    gate = asyncio.Event()
    world.runner.script = blocked_on(gate)
    await call(world, "POST", "/conversation/messages", {"text": "go"}, PROXY)
    page = (await call(world, "GET", "/conversation/messages", None, phone())).json()
    read = asyncio.create_task(call(world, "GET", f"/conversation/messages?after=0&seen={'x'}", None, phone()))
    await asyncio.sleep(0.05)
    await call(world, "PUT", f"/a2ui/devices/{device.id}/chat", {"allowed": False}, PROXY)
    answer = await asyncio.wait_for(read, 3)
    assert answer.status_code == 403 and "messages" not in answer.json()
    assert page["messages"]
    gate.set()


async def test_a_permission_taken_back_ends_the_replies_the_phone_started_and_only_those(world) -> None:
    device = world.devices.add(allowed=True)
    gate = asyncio.Event()
    world.runner.script = blocked_on(gate)
    mine = (await call(world, "POST", "/conversation/messages", {"text": "from the phone"}, phone())).json()["id"]
    theirs = (await call(world, "POST", "/conversation/messages", {"text": "from the owner"}, PROXY)).json()["id"]
    await until(lambda: len(world.chat._turns) == 2 and world.chat._turns[mine].parts)  # the second waits for the first
    await call(world, "PUT", f"/a2ui/devices/{device.id}/chat", {"allowed": False}, OWNER)
    await until(lambda: mine not in world.chat._turns)
    assert theirs in world.chat._turns  # the owner's own reply runs on
    by_id = {r.id: r for r in await rows_of(world)}
    assert by_id[mine].status == "interrupted"
    gate.set()
    await settled_(world)


@pytest.mark.parametrize("revoked", [False, True])
@pytest.mark.parametrize("card", [True, False])
async def test_a_message_on_its_way_when_the_permission_is_taken_back_starts_nothing(world, revoked, card) -> None:
    body = {"text": "from the phone"}
    if card:
        turn = await world.chat._begin("companion", "Help")
        part = owner_chat.chat_card.part({"title": "Choose", "buttons": ["Yes"]})
        turn.parts.append(part)
        await world.chat.finish(turn, "done")
        body = {"card": {"message": turn.id, "id": part["id"], "button": "b1"}}
    device = world.devices.add(allowed=True)
    gate, begin = asyncio.Event(), world.chat._begin
    world.runner.script = blocked_on(gate)

    async def begin_late(*args, **kw):  # the check of the call has passed, its reply is not there yet
        if revoked:
            await world.devices.revoke(device)
        else:
            await call(world, "PUT", f"/a2ui/devices/{device.id}/chat", {"allowed": False}, OWNER)
        return await begin(*args, **kw)

    world.chat._begin = begin_late
    answer = await call(world, "POST", "/conversation/messages", body, phone())
    assert (answer.status_code, code_of(answer)) == (
        403,
        "DEVICE_TOKEN_REJECTED" if revoked else "DEVICE_CHAT_NOT_ALLOWED",
    )
    await settled_(world)  # though nothing opens the gate
    replies = [r for r in await rows_of(world) if r.role == "assistant" and r.origin == "phone"]
    assert [r.status for r in replies] == ["interrupted"]
    assert not world.runner.calls


@pytest.mark.parametrize("taken_back", ["before the lookup", "during the lookup"])
async def test_no_reply_runs_while_the_phone_is_checked_again(world, taken_back) -> None:
    """The real lookup waits for the database; a reply that ran meanwhile could not be undone."""
    device = world.devices.add(allowed=True)
    lookup, begin, verify = asyncio.Event(), world.chat._begin, world.devices.verify

    async def take_back():
        await call(world, "PUT", f"/a2ui/devices/{device.id}/chat", {"allowed": False}, OWNER)

    async def slow_verify(token):
        found = None if taken_back == "before the lookup" else await verify(token)
        await lookup.wait()
        return found or await verify(token)

    async def begin_late(*args, **kw):
        if taken_back == "before the lookup":
            await take_back()
        turn = await begin(*args, **kw)
        world.devices.verify = slow_verify
        return turn

    world.chat._begin = begin_late
    send = asyncio.create_task(call(world, "POST", "/conversation/messages", {"text": "from the phone"}, phone()))
    await until(lambda: world.devices.verify is slow_verify)
    await asyncio.sleep(0.05)  # time for a reply that does not wait
    if taken_back == "during the lookup":
        await take_back()  # the lookup has read the old permission
    lookup.set()
    await send
    await settled_(world)
    assert world.runner.calls == []
    assert [r.status for r in await rows_of(world) if r.role == "assistant"] == ["interrupted"]


async def test_the_owner_can_stop_a_reply_whose_phone_is_still_being_checked(world) -> None:
    world.devices.add(allowed=True)
    lookup, begin, verify = asyncio.Event(), world.chat._begin, world.devices.verify

    async def slow_verify(token):
        await lookup.wait()
        return await verify(token)

    async def begin_then_slow(*args, **kw):
        turn = await begin(*args, **kw)
        world.devices.verify = slow_verify
        return turn

    world.chat._begin = begin_then_slow
    send = asyncio.create_task(call(world, "POST", "/conversation/messages", {"text": "from the phone"}, phone()))
    await until(lambda: world.devices.verify is slow_verify)
    (reply,) = world.chat._turns
    assert (await call(world, "POST", f"/conversation/messages/{reply}/stop", None, PROXY)).status_code == 200
    lookup.set()
    assert (await send).status_code == 202
    await settled_(world)
    assert world.runner.calls == []
    assert [r.status for r in await rows_of(world) if r.role == "assistant"] == ["stopped"]


@pytest.mark.parametrize("ended_by", ["the end of the server", "a cancelled request"])
async def test_a_reply_that_waits_for_the_check_ends_without_having_run(world, ended_by) -> None:
    lookup = asyncio.Event()
    send = asyncio.create_task(world.chat.send("from the phone", None, origin="phone", recheck=lookup.wait))
    await until(lambda: world.chat._turns)
    if ended_by == "a cancelled request":
        await asyncio.sleep(0)  # into the check
        send.cancel()
        with pytest.raises(asyncio.CancelledError):
            await send
    else:
        closing = asyncio.create_task(world.chat.close())
        await asyncio.sleep(0)
        lookup.set()
        await closing
        await send
    await settled_(world)
    assert world.runner.calls == []
    assert [r.status for r in await rows_of(world) if r.role == "assistant"] == ["interrupted"]


async def test_a_phone_that_cannot_be_checked_after_its_send_gets_a_503_and_its_repeat_the_same_reply(world) -> None:
    world.devices.add(allowed=True)
    gate, begin = asyncio.Event(), world.chat._begin
    world.runner.script = blocked_on(gate)

    async def begin_late(*args, **kw):
        world.devices.error = ConnectionError("down")
        return await begin(*args, **kw)

    world.chat._begin = begin_late
    message = {"text": "from the phone", "client_id": "c1"}
    answer = await call(world, "POST", "/conversation/messages", message, phone())
    assert (answer.status_code, code_of(answer)) == (503, "PROOF_NOT_CHECKED")
    await settled_(world)  # though nothing opens the gate
    assert [r.status for r in await rows_of(world) if r.role == "assistant"] == ["interrupted"]
    runs = len(world.runner.calls)
    world.chat._begin, world.devices.error = begin, None  # the lookup works again
    again = await call(world, "POST", "/conversation/messages", message, phone())
    stored = {r.role: r.id for r in await rows_of(world)}
    assert (again.status_code, again.json()) == (202, {"id": stored["assistant"]})
    assert len(await rows_of(world)) == 2 and len(world.runner.calls) == runs and not world.chat._turns


@pytest.mark.parametrize("repeat", [False, True])
async def test_a_failed_lookup_after_a_send_leaves_the_phones_running_reply_alone(world, repeat) -> None:
    world.devices.add(allowed=True)
    gate, begin = asyncio.Event(), world.chat._begin
    world.runner.script = blocked_on(gate)
    first = {"text": "first", "client_id": "c1"}
    running = (await call(world, "POST", "/conversation/messages", first, phone())).json()["id"]
    await until(lambda: world.chat._turns[running].parts)

    async def begin_late(*args, **kw):
        world.devices.error = ConnectionError("down")
        return await begin(*args, **kw)

    world.chat._begin = begin_late
    message = first if repeat else {"text": "second", "client_id": "c2"}
    answer = await call(world, "POST", "/conversation/messages", message, phone())
    assert (answer.status_code, code_of(answer)) == (503, "PROOF_NOT_CHECKED")
    await until(lambda: len(world.chat._turns) == 1)
    assert not world.chat._turns[running].cut
    gate.set()
    await settled_(world)
    replies = [r.status for r in sorted(await rows_of(world), key=lambda r: r.id) if r.role == "assistant"]
    assert replies == (["done"] if repeat else ["done", "interrupted"])


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/conversation/messages", {"text": "from the phone"}),
        ("/conversation/messages", {"text": "/new", "client_id": "n1"}),
        ("/conversation/new", {"client_id": "n2"}),
    ],
)
async def test_a_permission_taken_back_while_the_body_arrives_leaves_nothing(world, monkeypatch, path, body) -> None:
    device = world.devices.add(allowed=True)
    read_body = owner_chat._body

    async def slow_body(request):
        monkeypatch.setattr(owner_chat, "_body", read_body)
        await world.devices.set_chat_allowed(device.id, False)
        return await read_body(request)

    monkeypatch.setattr(owner_chat, "_body", slow_body)
    answer = await call(world, "POST", path, body, phone())
    assert (answer.status_code, code_of(answer)) == (403, "DEVICE_CHAT_NOT_ALLOWED")
    assert await rows_of(world) == [] and world.runner.calls == []


async def test_a_permission_taken_back_ends_a_waiting_read_before_the_pause_of_a_running_reply(world, monkeypatch):
    monkeypatch.setattr(owner_chat, "GATHER_SECONDS", 30.0)
    device = world.devices.add(allowed=True)
    gate = asyncio.Event()
    world.runner.script = blocked_on(gate)
    reply = (await call(world, "POST", "/conversation/messages", {"text": "go"}, PROXY)).json()["id"]
    await until(lambda: world.chat._turns[reply].parts)
    read = await waiting_read(world, phone())
    await call(world, "PUT", f"/a2ui/devices/{device.id}/chat", {"allowed": False}, PROXY)
    assert (await asyncio.wait_for(read, 3)).status_code == 403
    gate.set()


async def test_revoking_a_phone_ends_its_replies_too(world) -> None:
    device = world.devices.add(allowed=True)
    gate = asyncio.Event()
    world.runner.script = blocked_on(gate)
    mine = (await call(world, "POST", "/conversation/messages", {"text": "x"}, phone())).json()["id"]
    await until(lambda: world.chat._turns and all(t.parts for t in world.chat._turns.values()))
    await world.devices.revoke(device)
    await until(lambda: mine not in world.chat._turns)
    assert {r.id: r.status for r in await rows_of(world)}[mine] == "interrupted"


async def test_a_phone_paired_again_starts_without_the_permission(world) -> None:
    """The store gives a new device the default (see the real-store tests); here the guard reads that flag."""
    world.devices.add(TOKEN, allowed=True)
    world.devices.add(OTHER_TOKEN)  # the new pairing: a new token, a new device
    assert (await call(world, "GET", "/conversation/messages", None, phone(OTHER_TOKEN))).status_code == 403


# ---- who may set it ------------------------------------------------------------------------------------------------


async def test_a_device_token_does_not_set_the_permission(world) -> None:
    device = world.devices.add(allowed=False)
    for headers in (phone(), {**phone(), "X-Nous-Owner-Secret": "wrong"}, {**phone(), "X-Nous-Proxy-Secret": "wrong"}):
        response = await call(world, "PUT", f"/a2ui/devices/{device.id}/chat", {"allowed": True}, headers)
        assert (response.status_code, response.json()) == (403, {"error": "forbidden"})  # the owner-only guard
    assert world.devices.by_token[TOKEN].chat_allowed is False
    assert world.devices.lookups == 0  # a device token is not even looked up on this route


async def test_an_allowed_phone_cannot_reach_the_owners_routes_or_the_chat_endpoints(world) -> None:
    device = world.devices.add(allowed=True)
    for method, path, body in (
        ("GET", "/a2ui/devices", None),
        ("DELETE", f"/a2ui/devices/{device.id}", None),
        ("POST", "/a2ui/devices/pairings", {}),
        ("PUT", f"/a2ui/devices/{device.id}/chat", {"allowed": True}),
    ):
        assert (await call(world, method, path, body, phone())).status_code == 403, path


async def test_the_owner_and_the_proxy_set_it_and_a_bad_body_or_device_is_refused(world) -> None:
    device = world.devices.add(allowed=False)
    path = f"/a2ui/devices/{device.id}/chat"
    for headers in (OWNER, PROXY):
        assert (await call(world, "PUT", path, {"allowed": True}, headers)).status_code == 200
        assert world.devices.by_token[TOKEN].chat_allowed is True
        assert (await call(world, "PUT", path, {"allowed": False}, headers)).status_code == 200
        assert world.devices.by_token[TOKEN].chat_allowed is False
    for bad in ({}, {"allowed": "yes"}, {"allowed": 1}, {"allowed": True, "x": 1}, [True]):
        assert (await call(world, "PUT", path, bad, OWNER)).status_code == 400, bad
    assert (await call(world, "PUT", f"/a2ui/devices/{uuid.uuid4()}/chat", {"allowed": True}, OWNER)).status_code == 404
    text = await world.client.put(path, headers={**PROXY, "content-type": "text/plain"}, content=b'{"allowed":true}')
    assert text.status_code == 415 and world.devices.by_token[TOKEN].chat_allowed is False


async def test_a_proxy_secret_with_a_device_token_is_the_proxy(world) -> None:
    """The secret is the proof; the token beside it is not looked at, so it grants nothing and takes nothing."""
    world.devices.add(allowed=False)
    both = {**PROXY, DEVICE_TOKEN_HEADER: TOKEN}
    response = await call(world, "POST", "/conversation/messages", {"text": "hi"}, both)
    assert response.status_code == 202 and world.devices.lookups == 0
    await settled_(world)
    assert {r.origin for r in await rows_of(world)} == {"companion"}
    # and a proxy call that is not JSON is 415 whatever token it carries
    text = await world.client.post(
        "/conversation/new", headers={"X-Nous-Proxy-Secret": PROXY_SECRET, DEVICE_TOKEN_HEADER: TOKEN}, content=b""
    )
    assert text.status_code == 415


async def test_head_is_checked_like_get(world) -> None:
    world.devices.add(allowed=False)
    denied = await world.client.head("/conversation/messages", headers=phone())
    assert denied.status_code == 403
    world.devices.add(OTHER_TOKEN, allowed=True)
    assert (await world.client.head("/conversation/messages", headers=phone(OTHER_TOKEN))).status_code == 200


# ---- the real store ------------------------------------------------------------------------------------------------


async def test_the_real_store_default_flag_and_agent_scope(db) -> None:
    from nous.api.companion_devices import token_digest

    a, b = f"perm-a-{uuid.uuid4().hex[:8]}", f"perm-b-{uuid.uuid4().hex[:8]}"
    store_a, store_b = DeviceStore(db, a), DeviceStore(db, b)
    token, device_id = "nd1_" + uuid.uuid4().hex + "C" * 11, uuid.uuid4()
    async with db.session() as s:
        s.add(A2uiDevice(agent_id=a, id=device_id, name="P", token_sha256=token_digest(token), installation_id="i"))
        await s.commit()
    assert (await store_a.verify(token)).chat_allowed is False  # off by default
    assert await store_b.set_chat_allowed(device_id, True) is None  # another agent's store cannot set it
    assert await store_a.set_chat_allowed("not-a-uuid", True) is None
    assert await store_a.set_chat_allowed(device_id, True) == "P"
    assert (await store_a.verify(token)).chat_allowed is True
    listed = (await store_a.list_devices())[0]
    assert listed["chat_allowed"] is True
    assert await store_a.revoke(device_id) is True
    assert await store_a.verify(token) is None  # a revoked device has nothing
    assert await store_a.set_chat_allowed(device_id, True) is None  # and cannot be given it
    assert (await store_a.list_devices())[0]["chat_allowed"] is False


@pytest.mark.postgres_only
async def test_the_real_store_starts_a_phone_paired_again_without_the_permission(db) -> None:
    store = DeviceStore(db, f"perm-{uuid.uuid4().hex[:8]}")
    device, old = await store.create("Pixel", "inst")
    await store.set_chat_allowed(device.id, True)
    assert (await store.verify(old)).chat_allowed is True
    _again, new = await store.create("Pixel", "inst")
    assert (await store.verify(new)).chat_allowed is False
    assert await store.verify(old) is None


async def test_a_phone_never_joins_the_owners_chat_through_the_chat_entries(world) -> None:
    """/chat and /chat/stream prove the owner with the owner's or the proxy's secret only (``grants(OWNER)``): a device
    the owner allowed to use the /conversation routes still gets a session of its own there."""
    from starlette.requests import Request

    world.devices.add(allowed=True)
    request = Request(
        {"type": "http", "method": "POST", "headers": [(DEVICE_TOKEN_HEADER.lower().encode(), TOKEN.encode())]}
    )
    body = {"platform": "telegram", "chat_id": 42, "session_id": "tg-old"}
    entry = await world.chat.admit(request, body, "text")
    assert entry.turn is None and entry.channel is None
    assert await rows_of(world) == []


async def test_taking_back_one_phones_permission_leaves_another_phone_alone(world) -> None:
    first = world.devices.add(TOKEN, allowed=True)
    world.devices.add(OTHER_TOKEN, allowed=True)
    await call(world, "PUT", f"/a2ui/devices/{first.id}/chat", {"allowed": False}, OWNER)
    assert (await call(world, "GET", "/conversation/messages", None, phone())).status_code == 403
    assert (await call(world, "GET", "/conversation/messages", None, phone(OTHER_TOKEN))).status_code == 200


async def test_turning_the_permission_on_sends_one_telegram_line_and_off_sends_none(world, monkeypatch) -> None:
    sent: list[str] = []

    class Http:
        async def post(self, url, json=None, timeout=None):
            sent.append(json["text"])

    world.settings.telegram_bot_token, world.settings.telegram_chat_id = "t", "42"
    routes = build_device_routes(
        store=world.devices, desk=PairingDesk(), guard=world.chat._guard, settings=world.settings, http=Http()
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=Starlette(routes=routes)), base_url="http://nous")
    device = world.devices.add(allowed=False)
    path = f"/a2ui/devices/{device.id}/chat"
    await client.put(path, headers=OWNER, content=b'{"allowed": true}')
    await client.put(path, headers=OWNER, content=b'{"allowed": false}')
    await client.aclose()
    assert len(sent) == 1 and sent[0] == (
        "Chat with Nous switched on for companion device: Pixel. "
        "If you did not just do this, open Devices in the dashboard and revoke it."
    )
    assert TOKEN not in sent[0]


async def test_upload_rechecks_device_after_stream_and_requires_proxy_header(world, tmp_path):
    world.settings.attachments_enabled = True
    world.chat.files.root = tmp_path
    device = world.devices.add(allowed=True)
    path = "/conversation/files"

    async def slow():
        yield b"part one"
        await world.devices.set_chat_allowed(device.id, False)
        yield b"part two"

    raw = {"content-type": "text/plain", "X-Nous-Filename": "hello.txt"}
    answer = await world.client.post(path, headers={**phone(), **raw}, content=slow())
    assert (answer.status_code, code_of(answer)) == (403, "DEVICE_CHAT_NOT_ALLOWED")
    simple = {**PROXY, "content-type": "text/plain"}
    assert (await world.client.post(path, headers=simple, content=b"hello")).status_code == 415
    assert not list(tmp_path.iterdir())
    authorized = {**PROXY, **raw}
    assert (await world.client.post(path, headers=authorized, content=b"hello")).status_code == 201
    assert (await world.client.post("/conversation/messages", headers=authorized, content=b"{}")).status_code == 415


@pytest.mark.parametrize("switch_off", [False, True])
async def test_permission_rechecked_before_search_results_leave(world, switch_off):
    device = world.devices.add(allowed=True)
    entered, release = world.db.pause = asyncio.Event(), asyncio.Event()
    request = asyncio.create_task(call(world, "POST", "/conversation/search", {"q": "hello"}, phone()))
    await asyncio.wait_for(entered.wait(), 3)
    if switch_off:
        world.settings.companion_chat_enabled = False
    else:
        await world.devices.set_chat_allowed(device.id, False)
    release.set()
    response = await request
    assert response.status_code == (404 if switch_off else 403)
    assert "hits" not in response.json()
