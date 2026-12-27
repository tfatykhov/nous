"""Only a verified, current choice on the owner's draft may start it."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from goal_routes_support import OWNER, PACING_ON, PROXY, make_env
from sqlalchemy import select
from test_a2ui_actions import JSON, _body
from test_telegram_goal_intake import fields, signed

from nous import telegram_intake
from nous.a2ui.actions import ActionRouter
from nous.a2ui.service import ReservedDedupKeyError, SurfaceService
from nous.api.owner_chat import Turn
from nous.goals import chat_drafts
from nous.goals.store import GoalRefused
from nous.storage.models import A2uiSurface, ChatMessage
from nous.telegram_bot import NousTelegramBot

pytestmark = pytest.mark.postgres_only
PLAN = dict(title="Compare rail connections", objective="Collect weekday options", done_when="List travel times")


async def chat(db, w, origin="web", session=None):
    session = session or str(uuid4())
    async with db.session() as s:
        info = dict(origin=origin, agent_id=w.settings.agent_id, session_id=session)
        user = ChatMessage(role="user", parts=[{"type": "text", "text": "Plan a trip"}], **info)
        s.add(user)
        await s.flush()
        reply = ChatMessage(role="assistant", status="running", reply_to=user.id, **info)
        s.add(reply)
        await s.commit()
    turn = Turn(reply.id, origin, session)
    return chat_drafts.tool(db, w.settings, SurfaceService(db, w.settings), turn)[1]


async def test_owner_tap_is_required_and_only_starts_once(db):
    w = make_env(db, **PACING_ON, companion_chat_enabled=True)
    prepare = await chat(db, w)
    message, failed = await prepare(**PLAN)
    assert not failed, message
    [goal] = await w.store.list()
    assert goal.state == "draft" and goal.proposed_by == "agent"
    key = chat_drafts.PREFIX + goal.chat_offer["nonce"]
    service = SurfaceService(db, w.settings)
    with pytest.raises(ReservedDedupKeyError):
        await service.push_built(chat_drafts.card(goal), dedup_key=key)
    async with db.session() as s:
        row = await s.scalar(select(A2uiSurface).where(A2uiSurface.dedup_key == key))
    assert row.allowed_actions == ["approval.choose"]
    assert [o["label"] for o in row.data_model["options"]] == ["Start", "Change", "Not now"]
    assert "Results come back to this chat" in row.data_model["summary"]
    router = ActionRouter(db, w.settings, service)

    async def tap(owner):
        return await router.handle(
            _body(
                "approval.choose",
                row.surface_id,
                nonce=row.nonce,
                context={"optionId": "start"},
                source_component_id="opt_0",
            ),
            content_type=JSON,
            owner_verified=owner,
        )

    assert (await tap(False))[0] == 403
    assert (await w.store.get(goal.id)).state == "draft"
    status, payload = await tap(True)
    assert status == 200 and payload["resolved"], payload
    assert (await w.store.get(goal.id)).state == "active"
    with pytest.raises(GoalRefused):
        await chat_drafts.choose(
            db, w.settings, goal.chat_offer["nonce"], "start", proof="companion", session=row.session_id
        )


async def test_change_and_not_now_and_stale_revision(db):
    w = make_env(db, **PACING_ON, companion_chat_enabled=True)
    session = str(uuid4())

    async def offer(**args):
        prepare = await chat(db, w, session=session)
        return await prepare(**{**PLAN, **args})

    async def choose(nonce, choice, room=session):
        return await chat_drafts.choose(db, w.settings, nonce, choice, proof="companion", session=room)

    assert not (await offer())[1]
    [goal] = await w.store.list()
    first = goal.chat_offer["nonce"]
    assert (await offer())[1]
    with pytest.raises(GoalRefused):
        await choose(first, "start", "another")
    assert "next message" in await choose(first, "change")
    assert not (await offer(title="Compare weekend trains"))[1]
    [changed] = await w.store.list()
    assert goal.id == changed.id and changed.title == "Compare weekend trains"
    with pytest.raises(GoalRefused):
        await choose(first, "start")
    assert "No goal started" in await choose(changed.chat_offer["nonce"], "later")
    assert (await offer())[1]
    session = str(uuid4())
    assert not (await offer())[1]
    latest = (await w.store.list())[-1]
    await w.store.extend_deadline(latest.id, actor="owner", days=1)
    with pytest.raises(GoalRefused):
        await choose(latest.chat_offer["nonce"], "start", session)


async def test_telegram_only_the_owner_tap_for_this_chat(db, monkeypatch):
    w = make_env(db, **PACING_ON, companion_chat_enabled=True, telegram_bot_token="test-bot", telegram_chat_id="42")
    monkeypatch.setattr(chat_drafts, "_telegram", AsyncMock())
    prepare = await chat(db, w, "telegram")
    assert not (await prepare(**PLAN))[1]
    [goal] = await w.store.list()
    body = fields("f099:g:" + goal.chat_offer["nonce"] + ":start")
    proof = {"X-Nous-Telegram-Proof": telegram_intake.signature("test-bot", **body, tap=True)}

    async def post(headers):
        return await w.call("POST", "/goals/telegram-choice", json=body, headers=headers)

    assert (await post(signed(body))).status_code == 403
    assert (await post(PROXY | proof)).status_code == 403
    bot = NousTelegramBot("test-bot", owner_chat_id=42, owner_route_secret="test-owner", allowed_users={42, 84})
    bot._answer_callback = AsyncMock()
    bot._send_owner = AsyncMock()
    bot._owner_post = AsyncMock(return_value=(200, {"message": "Started"}))
    query = dict(id="1", data=body["text"], message={"chat": {"id": 42}, "message_id": 777})
    await bot._handle_callback({**query, "from": {"id": 84}})
    bot._owner_post.assert_not_called()
    await bot._handle_callback({**query, "from": {"id": 42}})
    assert bot._owner_post.call_args.args[2]["X-Nous-Telegram-Proof"] == proof["X-Nous-Telegram-Proof"]
    assert (await post(OWNER | proof)).status_code == 200
    assert (await post(OWNER | proof)).status_code == 409
    assert (await w.store.get(goal.id)).state == "active"
