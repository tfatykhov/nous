"""The card reads and the push registration need the owner, the login proxy or a paired phone: with
``companion_proof_required`` off a call without proof is answered and logged, on it is refused. No Postgres."""

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import delete

from nous.a2ui.push import PushService
from nous.api.companion_devices import Device, DeviceStore
from nous.api.rest import create_app
from nous.config import Settings
from nous.storage.models import A2uiDevice, A2uiPushInstallation
from tests.test_a2ui_rest import FakeActionRouter

GOOD = "nd1_" + "a" * 43
GONE = "nd1_" + "b" * 43
ERR = "nd1_" + "c" * 43
DEV = Device(id=uuid.uuid4(), name="p", installation_id="inst-1")
OWN = {"X-Nous-Owner-Secret": "o"}
PROXY = {"X-Nous-Proxy-Secret": "p"}
J = {"content-type": "application/json"}


def digest() -> str:
    """A token digest: the table checks for 64 hex characters."""
    return hashlib.sha256(uuid.uuid4().bytes).hexdigest()


class Svc:
    def __init__(self):
        self.q = asyncio.Queue()
        self.un = 0

    def subscribe(self):
        return self.q

    def unsubscribe(self, q):
        self.un += 1

    async def replay(self, since):
        return []

    async def latest_seq(self):
        return 1

    async def live_index(self):
        return {"latest_seq": 1, "surfaces": []}

    async def snapshot(self, i):
        return {"x": i}, 1


class Router(FakeActionRouter):
    async def handle_call(self, body, **kwargs):
        self.calls.append(kwargs)
        return 200, {}


class Push:
    def __init__(self):
        self.calls = []

    async def register(self, i, **k):
        self.calls.append(("put", i))
        return 200, {"ok": True}

    async def deregister(self, i, **k):
        self.calls.append(("del", i))
        return 200, {"ok": True}

    async def send_test(self, i):
        self.calls.append(("test", i))
        return 200, {"ok": True}


def app_(monkeypatch, on, router=None):
    revoked = []

    async def verify(self, token):
        if token == ERR:
            raise RuntimeError("db " + token)
        return DEV if token == GOOD and not revoked else None

    async def revoke(self, device_id):
        revoked.append(device_id)
        await self._run_hooks(DEV)
        return True

    monkeypatch.setattr(DeviceStore, "verify", verify)
    monkeypatch.setattr(DeviceStore, "revoke", revoke)
    s = Settings(
        _env_file=None,
        companion_proof_required=on,
        a2ui_enabled=True,
        owner_route_secret_sha256=hashlib.sha256(b"o").hexdigest(),
        mcp_client_ui_secret_sha256=hashlib.sha256(b"p").hexdigest(),
    )
    x = SimpleNamespace()
    svc, push = Svc(), Push()
    app = create_app(
        x,
        x,
        SimpleNamespace(schedules=None),
        x,
        x,
        s,
        surface_service=svc,
        action_router=router or Router(),
        push_service=push,
    )
    return app, s, svc, push


async def call(app, m, p, **k):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://n") as c:
        return await c.request(m, p, **k)


PUSH = {"installation_id": "inst-1", "fcm_token": "t"}
CALLS = [
    ("GET", "/a2ui/surfaces", None),
    ("GET", "/a2ui/surfaces/s1", None),
    ("PUT", "/a2ui/push/tokens", PUSH),
    ("DELETE", "/a2ui/push/tokens/inst-1", None),
    ("POST", "/a2ui/push/test", PUSH),
    ("POST", "/a2ui/action", {"action": {}}),
    ("POST", "/a2ui/call", {"callAgentFunction": {}}),
]


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("m,p,i", CALLS)
async def test_matrix(monkeypatch, caplog, on, m, p, i):
    app, s, svc, push = app_(monkeypatch, on)
    kw = {"json": i} if i else {}
    for name, h, refusal in [
        ("none", {}, (403, "OWNER_PROOF_REQUIRED")),
        ("wrong", {"X-Nous-Owner-Secret": "z", "X-Nous-Device-Token": GOOD}, (403, "OWNER_PROOF_REQUIRED")),
        ("gone", {"X-Nous-Device-Token": GONE}, (403, "DEVICE_TOKEN_REJECTED")),
        # a fault is a 5xx: the phone's push worker tries again on that and gives up on a 403
        ("err", {"X-Nous-Device-Token": ERR}, (503, "PROOF_NOT_CHECKED")),
        ("owner", OWN, None),
        ("proxy", {**PROXY, **J}, None),
        ("device", {"X-Nous-Device-Token": GOOD}, None),
    ]:
        r = await call(app, m, p, headers=h, **kw)
        if on and refusal:
            body = r.json().get("agentFunctionResponse", r.json())  # the call route answers in its envelope
            assert ("agentFunctionResponse" in r.json()) == (p == "/a2ui/call"), name
            assert (r.status_code, body["error"]["code"]) == refusal, name
        else:
            assert r.status_code == 200, (name, r.text)
    lines = [x.getMessage() for x in caplog.records if x.getMessage().startswith("companion proof:")]
    done = "refused" if on else "let through"
    template = {"/a2ui/surfaces/s1": "/a2ui/surfaces/{surface_id}"}.get(p, p.replace("inst-1", "{installation_id}"))
    assert lines == [
        f"companion proof: {done} {m} {template} ({missing}; client other)"
        for missing in (
            "no proof header",
            "a secret that was not accepted",
            "a device token no paired phone holds",
            "a device token that was not checked",
        )
    ]
    for secret in (GOOD, GONE, ERR, "inst-1"):
        assert secret not in caplog.text


async def test_the_log_tells_the_app_a_browser_and_others_apart_once_per_window(monkeypatch, caplog):
    app, *_ = app_(monkeypatch, False)
    for agent in ("okhttp/5.5.0", "okhttp/5.5.0", "Mozilla/5.0 (X11)", "curl/8.5.0"):
        await call(app, "GET", "/a2ui/surfaces", headers={"user-agent": agent})
    lines = [x.getMessage() for x in caplog.records if x.getMessage().startswith("companion proof:")]
    assert [x.rsplit(" ", 1)[1] for x in lines] == ["app)", "browser)", "other)"]
    assert "Mozilla" not in " ".join(lines)


async def test_a_proxy_call_that_is_not_json_is_logged_as_that(monkeypatch, caplog):
    app, *_ = app_(monkeypatch, True)
    r = await call(app, "DELETE", "/a2ui/push/tokens/inst-1", headers=PROXY)
    assert r.status_code == 403
    assert "(the proxy's secret, not JSON; client other)" in caplog.text


async def test_other_installation(monkeypatch):
    for on in (True, False):
        app, s, svc, push = app_(monkeypatch, on)
        h = {"X-Nous-Device-Token": GOOD}
        rs = [
            await call(
                app, "PUT", "/a2ui/push/tokens", json={"installation_id": "inst-2", "fcm_token": "t"}, headers=h
            ),
            await call(app, "DELETE", "/a2ui/push/tokens/inst-2", headers=h),
            await call(app, "POST", "/a2ui/push/test", json={"installation_id": "inst-2"}, headers=h),
        ]
        assert [r.status_code for r in rs] == [403 if on else 200] * 3
        assert len(push.calls) == (0 if on else 3)
        if on:
            assert {r.json()["error"]["code"] for r in rs} == {"OWNER_PROOF_REQUIRED"}
        assert (
            await call(
                app, "PUT", "/a2ui/push/tokens", json={"installation_id": "inst-2", "fcm_token": "t"}, headers=OWN
            )
        ).status_code == 200


async def test_body_is_not_read_without_proof(monkeypatch):
    app, *_ = app_(monkeypatch, True)

    async def body():
        raise AssertionError("read")
        yield b""

    assert (await call(app, "PUT", "/a2ui/push/tokens", content=body(), headers=J)).status_code == 403


async def revoked_before_the_body(monkeypatch, on, path):
    router = Router()
    app, *_ = app_(monkeypatch, on, router)

    async def body():
        assert (await call(app, "DELETE", f"/a2ui/devices/{DEV.id}", headers=OWN)).status_code == 200
        yield b"{}"

    r = await call(app, "POST", path, content=body(), headers={"X-Nous-Device-Token": GOOD, **J})
    return r.status_code, r.json(), router.calls


async def test_the_caller_is_looked_up_again_once_the_body_is_there(monkeypatch):
    status, answer, calls = await revoked_before_the_body(monkeypatch, True, "/a2ui/action")
    assert (status, answer["error"]["code"], calls) == (403, "DEVICE_TOKEN_REJECTED", [])
    status, answer, calls = await revoked_before_the_body(monkeypatch, True, "/a2ui/call")
    assert (status, answer["agentFunctionResponse"]["error"]["code"], calls) == (403, "DEVICE_TOKEN_REJECTED", [])


async def test_the_router_is_told_the_caller_as_of_the_body_with_the_setting_off(monkeypatch):
    status, _, calls = await revoked_before_the_body(monkeypatch, False, "/a2ui/action")
    told = [(c["owner_verified"], c["caller"], c["proof_refusal"]) for c in calls]
    assert (status, told) == (200, [(False, "anonymous", "device_token_rejected")])


async def frames(app, headers):
    """drive the ASGI app by hand: ASGITransport buffers a stream"""
    out = asyncio.Queue()
    never = asyncio.Event()

    async def receive():
        if not getattr(receive, "sent", False):
            receive.sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await never.wait()

    async def send(m):
        await out.put(m)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/a2ui/stream",
        "raw_path": b"/a2ui/stream",
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "http_version": "1.1",
        "server": ("n", 80),
        "client": ("1", 1),
        "asgi": {"version": "3.0", "spec_version": "2.3"},
    }
    return asyncio.create_task(app(scope, receive, send)), out


@pytest.mark.parametrize(
    "headers,start_on,event,ends",
    [
        ({"X-Nous-Device-Token": GOOD}, True, "revoke", True),
        ({"X-Nous-Device-Token": GOOD}, False, "revoke+flip", True),
        ({"X-Nous-Device-Token": GOOD}, False, "flip", False),
        ({}, False, "flip", True),
        (OWN, False, "flip", False),
        ({"X-Nous-Device-Token": GOOD}, False, "revoke", False),
    ],
)
async def test_stream(monkeypatch, headers, start_on, event, ends):
    app, s, svc, push = app_(monkeypatch, start_on)
    task, out = await frames(app, headers)
    assert (await asyncio.wait_for(out.get(), 5))["status"] == 200
    await asyncio.sleep(0.05)
    svc.q.put_nowait((2, {"a": 1}))
    assert b'"a":1' in (await asyncio.wait_for(out.get(), 5))["body"]
    if "revoke" in event:  # through the route, so the hook's wiring is tested
        assert (await call(app, "DELETE", f"/a2ui/devices/{DEV.id}", headers=OWN)).status_code == 200
    if "flip" in event:
        object.__setattr__(s, "companion_proof_required", True)
    svc.q.put_nowait((3, {"secret": 1}))
    got = await asyncio.wait_for(out.get(), 5)
    if ends:
        assert got["body"] == b"" and not got.get("more_body")
        await asyncio.wait_for(task, 5)
        assert svc.un == 1
    else:
        assert b"secret" in got["body"]
        task.cancel()


async def test_filter(db, monkeypatch):
    s = Settings(_env_file=None, agent_id="proof-" + uuid.uuid4().hex[:6], companion_proof_required=False)
    svc = PushService(db, s)
    async with db.session() as ses:
        for i in ("paired", "unpaired", "revoked"):
            ses.add(A2uiPushInstallation(agent_id=s.agent_id, installation_id=i, fcm_token="t" * 20))
        ses.add(
            A2uiDevice(agent_id=s.agent_id, id=uuid.uuid4(), name="a", token_sha256=digest(), installation_id="paired")
        )
        ses.add(
            A2uiDevice(
                agent_id=s.agent_id,
                id=uuid.uuid4(),
                name="b",
                token_sha256=digest(),
                installation_id="revoked",
                revoked_at=datetime.now(UTC),
            )
        )
        await ses.commit()
    try:
        assert {i for i, _ in await svc._recipients()} == {"paired", "unpaired", "revoked"}
        s.companion_proof_required = True
        assert {i for i, _ in await svc._recipients()} == {"paired"}
        monkeypatch.setattr(PushService, "configured", True)
        monkeypatch.setattr(svc, "_access_token", AsyncMock(return_value="tok"))
        monkeypatch.setattr(svc, "_send_one", AsyncMock(return_value=(True, "", False)))
        assert (await svc.send_test("paired"))[0] == 200
        assert (await svc.send_test("unpaired"))[0] == 404  # the owner's own test too
        async with db.session() as ses:
            await ses.execute(delete(A2uiDevice).where(A2uiDevice.installation_id == "paired"))
            await ses.commit()
        assert await svc._recipients() == []
    finally:
        async with db.session() as ses:
            for table in (A2uiPushInstallation, A2uiDevice):
                await ses.execute(delete(table).where(table.agent_id == s.agent_id))
            await ses.commit()
