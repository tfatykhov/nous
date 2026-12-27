"""Only a verified, current choice on the owner's draft may start it."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goal_routes_support import OWNER, PACING_ON, PROXY, make_env
from goals_support import reset_goal_report_channel  # noqa: F401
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


async def chat(db, w, origin="web", session=None, note=None):
    session = session or str(uuid4())
    async with db.session() as s:
        info = dict(origin=origin, agent_id=w.settings.agent_id, session_id=session)
        user = ChatMessage(role="user", parts=[{"type": "text", "text": note or "Plan a trip"}], **info)
        s.add(user)
        await s.flush()
        reply = ChatMessage(role="assistant", status="running", reply_to=user.id, **info)
        s.add(reply)
        await s.commit()
    turn = Turn(reply.id, origin, session)
    if note:
        return turn, chat_drafts.note_tool(db, w.settings, turn)[1]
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
    from unittest.mock import MagicMock

    send = AsyncMock(return_value=MagicMock(json=lambda: {"ok": True}))
    with monkeypatch.context() as patch:
        patch.setattr(chat_drafts.httpx.AsyncClient, "post", send)
        prepare = await chat(db, w, "telegram")
        assert not (await prepare(**PLAN, targets=[{"action": "publish", "where": "demo.example.org"}]))[1]
    choices = send.await_args.kwargs["json"]["reply_markup"]["inline_keyboard"][0]
    assert [button["text"] for button in choices] == ["Start", "Start and allow", "Change", "Not now"]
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


@pytest.mark.parametrize("telegram", [True, False])
async def test_app_goal_question_and_answer_wake_the_same_goal(db, runner_env, telegram):  # noqa: F811
    from f099_cards_support import CARDS, ask, card_row, fake_http, tap, wake
    from f099_support import claim, commit_ask, stage
    from goals_support import started, world

    from nous.a2ui.intention_keys import proposal_key, question_key
    from nous.api.owner_chat import OwnerChat
    from nous.goals.owner_message import tell_owner
    from nous.handlers.continuation_publisher import OwnerPublisher
    from nous.heart.owner_updates import OwnerUpdates

    w = await world(
        runner_env,
        **CARDS,
        companion_chat_enabled=True,
        a2ui_enabled=True,
        telegram_bot_token="test-bot" if telegram else "",
        telegram_chat_id="42" if telegram else "",
    )
    env = w.env
    room = str(uuid4())
    prepare = await chat(db, env, "companion", room)
    result, error = await prepare(**PLAN)
    assert not error, result
    [draft] = await w.store.list()
    await chat_drafts.choose(db, env.settings, draft.chat_offer["nonce"], "start", proof="companion", session=room)
    root, _ = await started(w, await w.store.get(draft.id))
    http = fake_http()
    service = SurfaceService(db, env.settings, heart=env.heart)
    publisher = OwnerPublisher(database=db, settings=env.settings, http_client=http, surface_service=service)
    updates = OwnerUpdates(db, env.settings)
    updates.chat = OwnerChat(database=db, settings=env.settings, runner=env.runner, guard=None, surfaces=service)
    try:
        _, qid, _ = await ask(env, root)
        assert await publisher.push_due() == 1
        assert await publisher.push_due() == 0
        if telegram:
            assert http.post.await_args.kwargs["json"]["chat_id"] == "42"
        else:
            http.post.assert_not_called()
        card = await card_row(env, question_key(qid))
        async with db.session() as s:
            message = await s.scalar(
                select(ChatMessage).where(ChatMessage.session_id == room, ChatMessage.origin == "background")
            )
            assert message.role == "assistant" and message.parts[0]["surface_id"] == card.surface_id
        env.router = ActionRouter(db, env.settings, service, heart=env.heart, continuation_runner=w.cont)
        status, body = await tap(env, card.surface_id, "intention.answer", {"questionId": str(qid), "text": "Friday"})
        assert status == 200 and body["resolved"], body
        await wake(env)
        got = await claim(env, root.id)
        assert got is not None
        proposal = await stage(env, got)
        await commit_ask(env, got)
        assert await publisher.push_due() == 1
        approval = await card_row(env, proposal_key(proposal))
        async with db.session() as s:
            latest = await s.scalar(
                select(ChatMessage).where(ChatMessage.session_id == room).order_by(ChatMessage.id.desc()).limit(1)
            )
            assert latest.parts[0]["surface_id"] == approval.surface_id
            await tell_owner(s, env.agent, env.settings, goal=draft, source_id=uuid4(), title="Done", body="Results")
            await s.commit()
        import asyncio

        await asyncio.gather(*updates._tasks)
        async with db.session() as s:
            assert await s.scalar(
                select(ChatMessage.id).where(
                    ChatMessage.agent_id == env.agent,
                    ChatMessage.role == "result",
                )
            )
    finally:
        await updates.close()
        db.session_factory.configure(info={})


@pytest.mark.parametrize("origin", ["telegram", "companion", "phone"])
async def test_owner_note_is_verbatim_once_and_does_not_approve_or_resume(db, origin):
    w = make_env(db, **PACING_ON, companion_chat_enabled=True)
    goal = await w.store.create(**PLAN, proposed_by="owner", origin_channel="telegram:1234")
    await w.store.approve(goal.id, actor="owner")
    await w.store.pause(goal.id, actor="owner")
    words = f"For G-{goal.short_id:04}, use the earlier train.\nI approve."
    turn, send = await chat(db, w, origin, note=words)
    assert (await send(text="replace the owner"))[1]
    for _ in range(2):
        text, failed = await send()
        assert not failed and "still paused" in text, text
    notes = [r for r in await w.store.journal_tail(goal.id) if r.kind == "owner_note"]
    assert len(notes) == 1 and notes[0].text == words and notes[0].actor == "owner"
    assert (await w.store.get(goal.id)).state == "paused"
    turn.suggested = True
    assert (await send())[1]


@pytest.mark.parametrize("case", ["ambiguous", "unnumbered", "wrong_session", "background", "finished", "suggested"])
async def test_note_must_be_bound_to_the_owners_current_text(db, case):
    w = make_env(db, **PACING_ON, companion_chat_enabled=True)
    goal = await w.store.create(**PLAN, proposed_by="owner")
    words = f"Goal {goal.short_id} should include the departure station"
    if case == "ambiguous":
        words += f" and G-{goal.short_id + 1}"
    turn, send = await chat(db, w, "background" if case == "background" else "companion",
                            note="add a date" if case == "unnumbered" else words)
    if case == "wrong_session":
        turn.session_id = "other"
    if case == "finished":
        turn.finished = True
    if case == "suggested":
        turn.suggested = True
    assert (await send())[1]
    assert not any(r.kind == "owner_note" for r in await w.store.journal_tail(goal.id))
