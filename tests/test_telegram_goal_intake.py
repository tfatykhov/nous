import asyncio
from unittest.mock import AsyncMock

import pytest
from goal_routes_support import OWNER, PROXY, make_env

from nous.goals.telegram_intake import objective, signature
from nous.telegram_bot import NousTelegramBot, _RetryGoalIntake


@pytest.mark.parametrize(
    ("text", "task"),
    [
        ("Make a narrated video and send it here", "Make a narrated video and send it here"),
        (
            "Please investigate shipment delays in the background",
            "Please investigate shipment delays in the background",
        ),
        ("Could you prepare a report and send it to me?", "prepare a report and send it to me?"),
        ("Start a goal to compare travel times", "compare travel times"),
        ("/goal\nResearch local rail options", "Research local rail options"),
        ("Work on this in the background and send me the finished report here", ""),
        ("/goal", ""),
        ("How do I start a goal?", None),
        ("What if I asked you to make a narrated video and send it here?", None),
        ('She said: "Start a goal to make a video."', None),
        ("Make a narrated video and send it here, but don't create a goal.", None),
        ("Make a list of ways to send messages here", None),
        ('Write the sentence "make a movie and send it here" as an example.', None),
        ("Make it and send it here", ""),
        ("Start goal G-0007", None),
        ("Make a poster with a bicycle in the background of the picture", None),
    ],
)
def test_explicit_delegation(text, task):
    assert objective(text) == task


def fields(text="/goal Review rail timetables", sender=42):
    return {"chat_id": 42, "sender_id": sender, "message_id": 777, "text": text}


def signed(body):
    return {**OWNER, "X-Nous-Telegram-Proof": signature("test-bot", **body)}


@pytest.mark.postgres_only
async def test_owner_receipt_atomic_and_replay_never_restarts(db):
    w = make_env(db, telegram_bot_token="test-bot", telegram_chat_id="42")
    w.settings._goal_resource_mode = "on"
    body = fields()

    async def post(body, headers):
        return await w.call("POST", "/goals/telegram-intake", json=body, headers=headers)

    assert (await post(body, OWNER)).status_code == 403
    assert (
        await post(body, PROXY | {"X-Nous-Telegram-Proof": signed(body)["X-Nous-Telegram-Proof"]})
    ).status_code == 403
    other = fields(sender=84)
    assert (await post(other, signed(other))).status_code == 403
    assert (await post(fields("/goal different"), signed(body))).status_code == 403
    for text, expected in [("What is a goal?", "chat"), ("Work on this in the background", "clarify")]:
        msg = fields(text)
        assert (await post(msg, signed(msg))).json() == {"disposition": expected}
    results = await asyncio.gather(*(post(body, signed(body)) for _ in range(3)))
    first = results[0].json()
    assert first["state"] == "active" and all(r.json() == first for r in results)
    goals = await w.store.list()
    assert len(goals) == 1
    goal = goals[0]
    assert goal.telegram_message_id == 777 and goal.origin_channel == "telegram:42"
    assert goal.standing_resources and not goal.team and goal.delivery_rule is None
    assert goal.next_wake_at and goal.approved_at and goal.objective == "Review rail timetables"
    await w.store.pause(goal.id, actor="owner")
    assert (await post(body, signed(body))).json()["state"] == "paused"
    await w.store.cancel(goal.id, actor="owner")
    assert (await post(body, signed(body))).json()["state"] == "cancelled"
    w.settings._goal_resource_mode = "off"
    msg = fields("/goal Start a second task") | {"message_id": 778}
    assert (await post(msg, signed(msg))).json() == {"disposition": "chat"}
    assert len(await w.store.list()) == 1


async def test_bot_trust_boundary_and_lost_reply():
    bot = NousTelegramBot("test-bot", owner_chat_id=42, owner_route_secret="test-owner", allowed_users={42, 84})
    bot._send = AsyncMock()
    bot._owner_post = AsyncMock(
        side_effect=[(0, {}), (200, {"disposition": "goal", "goal": "G-0007", "state": "active"})]
    )
    message = {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": fields()["text"], "message_id": 777}
    try:
        for extra in [
            {"from": {"id": 84}},
            {"chat": {"type": "group", "id": 42}},
            {"forward_origin": {}},
            {"from": {"id": 42, "is_bot": True}},
            {"text": "How do goals work?"},
        ]:
            assert not await bot._handle_goal_request(message | extra)
        bot._owner_post.assert_not_called()
        with pytest.raises(_RetryGoalIntake):
            await bot._handle_goal_request(message)
        bot._send.assert_not_awaited()
        assert await bot._handle_goal_request(message)
        calls = bot._owner_post.await_args_list
        assert calls[0] == calls[1]
        assert calls[0].args[2]["X-Nous-Telegram-Proof"] == signed(fields())["X-Nous-Telegram-Proof"]
        bot._send.assert_awaited_once_with(42, "Goal G-0007 is active.")
    finally:
        await bot._http.aclose()


async def test_polling_keeps_unconfirmed_intake_offset(monkeypatch):
    bot = NousTelegramBot("test-bot", owner_chat_id=42, owner_route_secret="test-owner")
    update = {"update_id": 123}
    bot._tg = AsyncMock(side_effect=[{}, [update], [update], asyncio.CancelledError()])
    bot._handle_update = AsyncMock(side_effect=[_RetryGoalIntake(), None])
    monkeypatch.setattr("nous.telegram_bot.asyncio.sleep", AsyncMock())
    try:
        with pytest.raises(asyncio.CancelledError):
            await bot.start()
        assert [call.kwargs["params"]["offset"] for call in bot._tg.await_args_list[1:]] == [0, 123, 124]
    finally:
        await bot._http.aclose()
