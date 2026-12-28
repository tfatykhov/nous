"""The alert on the phone that asked, once its reply has ended: the real chat, push service and tables; only the push
network is a stand-in."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, update
from starlette.requests import Request
from test_owner_chat import OWNER_SECRET, blocked_on, card, ev, run_telegram, until
from test_owner_chat_phone import (
    OTHER_TOKEN,
    PROXY,
    TOKEN,
    call,
    phone,
    settled_,
    world,  # noqa: F401 (a fixture)
)

from nous.a2ui import push as push_module
from nous.a2ui.push import PushService
from nous.api.rest import create_app
from nous.config import Settings
from nous.storage.models import A2uiDevice, A2uiPushInstallation, ChatMessage

pytestmark = pytest.mark.postgres_only
SEND = "/conversation/messages"


class Network:
    """Google's side: answers each send with the next status (the last one stays) and keeps what was sent."""

    def __init__(self) -> None:
        self.answers: list = [200]
        self.sent: list[dict] = []
        self.before_answer = None

    async def post(self, url, content, **_):
        self.sent.append(json.loads(content)["message"])
        if self.before_answer:
            await self.before_answer()
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, json={}, request=httpx.Request("POST", url))


@pytest.fixture
async def w(world, db, monkeypatch):  # noqa: F811
    """Two paired phones that may chat, A (``TOKEN``) and B, and one installation without a paired phone."""
    vars(world.settings).update(
        a2ui_push_timeout_seconds=5,
        a2ui_android_package="app",
        companion_proof_required=False,
        heartbeat_quiet_start=0,
        heartbeat_quiet_end=23,
    )
    monkeypatch.setattr(push_module, "_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(PushService, "configured", True)
    network = Network()
    push = PushService(db, world.settings, http=network)
    push._client_config = SimpleNamespace(project_id="p")
    push._token, push._token_expiry = "tok", 2**31
    world.chat._push = push
    agent = world.settings.agent_id
    a, b = (world.devices.add(token, allowed=True) for token in (TOKEN, OTHER_TOKEN))
    async with db.session() as s:
        for name, device in (("A", a), ("B", b), ("unpaired", None)):
            iid = f"{agent}-{name}"
            s.add(A2uiPushInstallation(agent_id=agent, installation_id=iid, fcm_token=name))
            if device:
                s.add(
                    A2uiDevice(
                        id=device.id,
                        agent_id=agent,
                        installation_id=iid,
                        name=name,
                        token_sha256=uuid4().hex * 2,
                        chat_allowed=True,
                    )
                )
        await s.commit()
    world.push, world.network = push, network
    return world


async def drained(w) -> None:
    await settled_(w)
    await until(lambda: not w.chat._closing)


async def ask(w, headers=None, text="Is the garden ready?") -> int:
    answer = await call(w, "POST", SEND, {"text": text}, headers or phone())
    assert answer.status_code == 202
    return answer.json()["id"]


async def change(w, model, **values) -> None:
    async with w.db.inner.session() as s:
        await s.execute(update(model).where(model.agent_id == w.settings.agent_id).values(**values))
        await s.commit()


async def status_of(w, reply: int) -> str:
    async with w.db.inner.session() as s:
        return await s.scalar(select(ChatMessage.status).where(ChatMessage.id == reply))


async def fails(sid, text):
    yield ev("error", "no")
    raise RuntimeError("no")


async def test_only_the_phone_that_asked_is_told_at_once_and_without_words(w) -> None:
    """In quiet hours too (the whole day here)."""
    reply = await ask(w)
    await drained(w)
    (message,) = w.network.sent
    assert message["token"] == "A"
    # no "v": older apps ignore it
    phone_a = f"{w.settings.agent_id}-A"
    assert message["data"] == {"type": "reply", "id": str(reply), "status": "done", "installation": phone_a}
    assert message["android"]["priority"] == "HIGH" and message["android"]["ttl"] == "3600s"
    await ask(w, phone(OTHER_TOKEN))
    await drained(w)
    assert [m["token"] for m in w.network.sent] == ["A", "B"]


async def test_a_failed_reply_says_so(w) -> None:
    w.runner.script = fails
    reply = await ask(w)
    await drained(w)
    assert await status_of(w, reply) == "failed"
    assert [m["data"] for m in w.network.sent] == [
        {"type": "reply", "id": str(reply), "status": "failed", "installation": f"{w.settings.agent_id}-A"}
    ]


async def test_the_web_telegram_and_background_results_send_none(w) -> None:
    await ask(w, PROXY)
    await settled_(w)
    request = Request({"type": "http", "method": "POST", "headers": [(b"x-nous-owner-secret", OWNER_SECRET.encode())]})
    entry = await w.chat.admit(request, {"platform": "telegram", "chat_id": 42}, "hi")
    await run_telegram(w, entry)
    assert entry.turn.finished
    await w.chat.result(SimpleNamespace(id=1, agent_id=w.settings.agent_id, title="Garden", kind="result"))
    await drained(w)
    assert w.network.sent == []


async def test_a_reply_the_owner_stopped_sends_none(w) -> None:
    w.runner.script = blocked_on(asyncio.Event())
    reply = await ask(w)
    await until(lambda: w.runner.ran)
    await call(w, "POST", f"{SEND}/{reply}/stop", {}, phone())
    await drained(w)
    assert await status_of(w, reply) == "stopped" and w.network.sent == []


@pytest.mark.parametrize(
    ("model", "values"),
    [
        (A2uiDevice, {"chat_allowed": False}),
        (A2uiDevice, {"revoked_at": datetime(2026, 1, 1, tzinfo=UTC)}),
        (A2uiPushInstallation, {"notifications_enabled": False}),
    ],
)
async def test_what_was_switched_off_between_question_and_answer_counts(w, model, values) -> None:
    gate = asyncio.Event()
    w.runner.script = blocked_on(gate)
    reply = await ask(w)
    await change(w, model, **values)
    gate.set()
    await drained(w)
    assert await status_of(w, reply) == "done" and w.network.sent == []


async def test_the_chat_switched_off_meanwhile_sends_none(w) -> None:
    gate = asyncio.Event()
    w.runner.script = blocked_on(gate)
    await ask(w)
    w.settings.companion_chat_enabled = False
    gate.set()
    await drained(w)
    assert w.network.sent == []


async def test_a_push_service_that_hangs_or_raises_leaves_the_reply_alone(w, monkeypatch) -> None:
    gate = asyncio.Event()
    w.network.before_answer = gate.wait
    first = await ask(w)
    await until(lambda: w.network.sent)
    assert await status_of(w, first) == "done" and not w.chat._turns  # saved and ended before the push is
    gate.set()
    await drained(w)

    async def broken(*_):
        raise ConnectionError("down")

    monkeypatch.setattr(w.push, "notify_reply", broken)
    second = await ask(w)
    await drained(w)
    assert await status_of(w, second) == "done"


async def test_a_reply_that_could_not_be_saved_sends_none(w, monkeypatch) -> None:
    from nous.api import owner_chat

    monkeypatch.setattr(owner_chat, "SAVE_AGAIN_SECONDS", (0.01, 0.01))
    gate = asyncio.Event()
    w.runner.script = blocked_on(gate)
    await ask(w)
    await until(lambda: w.runner.ran)
    w.db.broken = True
    gate.set()
    await drained(w)
    assert w.network.sent == []


@pytest.mark.parametrize("role", [None, "user", "new"])
async def test_the_second_try_is_dropped_once_the_owner_wrote_or_began_anew(w, role) -> None:
    w.network.answers = [503, 200]

    async def meanwhile():
        w.network.before_answer = None
        if role:
            async with w.db.inner.session() as s:
                s.add(ChatMessage(agent_id=w.settings.agent_id, role=role, origin="phone"))
                await s.commit()

    w.network.before_answer = meanwhile
    await ask(w)
    await drained(w)
    assert len(w.network.sent) == (1 if role else 2)
    assert all(m == w.network.sent[0] for m in w.network.sent)  # the app takes both for one alert


@pytest.mark.parametrize("then", ["another question", "new chat"])
async def test_what_the_owner_did_while_the_reply_was_made_counts_too(w, then) -> None:
    gate = asyncio.Event()
    w.runner.script = blocked_on(gate)
    await ask(w)
    if then == "new chat":
        assert (await call(w, "POST", "/conversation/new", {}, phone())).status_code == 202
        told = []
    else:
        told = [await ask(w, text="And the pond?")]
    gate.set()
    await drained(w)
    assert [int(m["data"]["id"]) for m in w.network.sent] == told


@pytest.mark.parametrize(
    ("priority", "alerted", "sends"),
    [(2, "now", 0), (2, "before", 1), (2, None, 1), (1, "now", 1)],
    ids=["decision", "decision-updated-only", "decision-without-alert", "app"],
)
async def test_the_alert_of_a_decision_card_in_the_reply_is_enough(w, priority, alerted, sends) -> None:
    now = datetime.now(UTC)
    at = {"now": now + timedelta(seconds=30), "before": now - timedelta(hours=1), None: None}[alerted]

    async def script(sid, text):
        yield ev("text_delta", "Please decide.")
        row = card(SimpleNamespace(agent=w.settings.agent_id), f"{w.settings.agent_id}-card", "live")
        row.priority, row.push_notified_at = priority, at
        async with w.db.inner.session() as s:
            s.add(row)
            await s.commit()
        w.chat._shown(sid, row.surface_id, "Garden", "card")
        yield ev("done")

    w.runner.script = script
    await ask(w)
    await drained(w)
    assert len(w.network.sent) == sends


async def test_the_server_gives_the_chat_its_push_service(db) -> None:
    push = SimpleNamespace(configured=False)
    settings = Settings(_env_file=None, ANTHROPIC_API_KEY="test-key")
    app = create_app(*[SimpleNamespace()] * 4, db, settings, push_service=push)
    assert app.state.owner_chat._push is push
