"""A goal may finish only from a persisted, goal-bound receipt and settled work."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import journal, reset_goal_report_channel  # noqa: F401
from sqlalchemy import update
from test_goal_teams_assign import set_goal, world

from nous.goals import review_flow
from nous.storage.models import TelegramDelivery

pytestmark = pytest.mark.postgres_only


@pytest.fixture(autouse=True)
def _review_off(monkeypatch):
    """The receipt's finish with the owner's team review off (tests/test_team_review_finish.py has it on)."""
    monkeypatch.setattr(review_flow, "enabled", lambda _settings: False)

RULE = {"step_id": "s2", "required_steps": ["s1"], "chat_id": "-123", "artifact_path": "tasks/1/out/kept-1-video.mp4"}
PLAN = [
    {"id": "s1", "text": "Render", "status": "closed", "evidence": ["test"]},
    {"id": "s2", "text": "Deliver", "status": "open", "waits_for": ["s1"]},
]


async def saved(w, *, state="sent", **changes):
    now = datetime.now(UTC)
    row = TelegramDelivery(
        **{
            "goal_id": w.goal.id,
            "agent_id": w.agent,
            "producer_root_id": w.root.id,
            "step_id": RULE["step_id"],
            "path": RULE["artifact_path"],
            "chat_id": RULE["chat_id"],
            "sha256": "a" * 64,
            "attempt_id": uuid4(),
            "state": state,
            "message_id": 27 if state == "sent" else None,
            "sent_at": now if state == "sent" else None,
            **changes,
        }
    )
    async with w.db.session() as session:
        session.add(row)
        await session.commit()


async def test_concurrent_recovery_finishes_once_and_closes_session(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, delivery_rule=RULE, plan=PLAN)
    await saved(w)
    await asyncio.gather(w.store.reconcile_deliveries(), w.store.reconcile_deliveries())
    goal = await w.store.get(w.goal.id)
    assert goal.state == "done" and goal.finished_at and goal.next_wake_at is None
    assert goal.plan[1]["status"] == "closed" and goal.plan[1]["closed_session"] == w.row.n
    assert (await w.store.sessions(goal.id))[-1].ended_at
    states = [r for r in await journal(w, goal, "state") if "automatically" in r.text]
    assert len(states) == 1 and states[0].actor == "harness" and "telegram:-123/27" in states[0].evidence


@pytest.mark.parametrize("audio,expected", [(False, "active"), (True, "done")])
async def test_video_goal_recovery_checks_required_audio(runner_env, tmp_path, audio, expected):
    w = await world(runner_env, tmp_path)
    await set_goal(w, delivery_rule={**RULE, "video": "video_with_audio"}, plan=PLAN)
    await saved(w, media_evidence={
        "method": "sendVideo", "sha256": "a" * 64, "file_unique_id": "telegram-video",
        "duration_seconds": 3.0, "samples": [{"seconds": 0, "sha256": "b" * 64}], "audio_checked": audio,
    })
    await w.store.reconcile_deliveries()
    assert (await w.store.get(w.goal.id)).state == expected


@pytest.mark.parametrize("mismatch", ["path", "chat_id", "step_id", "producer_root_id"])
async def test_mismatched_receipt_does_not_close_goal(runner_env, tmp_path, mismatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, delivery_rule=RULE, plan=PLAN)
    await saved(w, **{mismatch: uuid4() if mismatch == "producer_root_id" else "wrong"})
    await w.store.reconcile_deliveries()
    assert (await w.store.get(w.goal.id)).state == "active"


async def test_review_after_send_can_finish_later_and_owner_pause_wins(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, delivery_rule=RULE, plan=[*PLAN, {"id": "s3", "text": "Review", "status": "open"}])
    await saved(w)
    await w.store.reconcile_deliveries()
    goal = await w.store.get(w.goal.id)
    assert goal.state == "active" and goal.plan[1]["status"] == "closed"
    await set_goal(w, plan=[*goal.plan[:2], dict(goal.plan[2], status="closed")])
    await w.store.pause(goal.id, actor="owner")
    await w.store.reconcile_deliveries()
    assert (await w.store.get(goal.id)).pause_reason == "owner"


async def test_stale_unknown_send_requires_attention_and_never_autocompletes(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, delivery_rule=RULE, plan=PLAN)
    await saved(w, state="unknown")
    await w.store.reconcile_deliveries()
    assert (await w.store.get(w.goal.id)).state == "active"
    async with w.db.session() as s:
        await s.execute(
            update(TelegramDelivery)
            .where(TelegramDelivery.goal_id == w.goal.id)
            .values(updated_at=datetime.now(UTC) - timedelta(days=1))
        )
        await s.commit()
    await w.store.reconcile_deliveries()
    goal = await w.store.get(w.goal.id)
    assert (goal.state, goal.pause_reason) == ("paused", "waiting_for_owner")
    assert goal.plan[1]["status"] == "open"


async def test_a_recurring_goals_delivery_closes_the_day_and_an_old_receipt_closes_no_later_day(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, delivery_rule=RULE, plan=PLAN, daily_at_minute=540)
    await saved(w)
    await w.store.reconcile_deliveries()
    goal = await w.store.get(w.goal.id)
    assert (goal.state, goal.finished_at) == ("active", None) and goal.next_wake_at is not None
    assert (await w.store.sessions(goal.id))[-1].ended_at
    days = [r for r in await journal(w, goal, "state") if r.text.startswith("Day ")]
    assert len(days) == 1 and days[0].actor == "harness" and "telegram:-123/27" in days[0].evidence
    await w.store.reconcile_deliveries()  # no session is open: nothing more is closed
    assert (await w.store.get(goal.id)).next_wake_at == goal.next_wake_at
    assert await w.driver.start_session(goal.id, trigger="run_now")  # the next day's session
    await w.store.reconcile_deliveries()
    assert (await w.store.sessions(goal.id))[-1].ended_at is None  # day 1's receipt is not day 2's delivery
    assert len([r for r in await journal(w, goal, "state") if r.text.startswith("Day ")]) == 1
    async with w.db.session() as s:  # day 1's send left unknown does not pause day 2
        await s.execute(
            update(TelegramDelivery)
            .where(TelegramDelivery.goal_id == goal.id)
            .values(state="unknown", message_id=None, sent_at=None, updated_at=datetime.now(UTC) - timedelta(days=1))
        )
        await s.commit()
    await w.store.reconcile_deliveries()
    assert (await w.store.get(goal.id)).state == "active"


async def test_a_closed_days_receipt_stays_used_when_the_goal_stops_running_daily(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    plan = [{"id": "s2", "text": "Deliver", "status": "open"}]
    await set_goal(w, delivery_rule={**RULE, "required_steps": []}, plan=plan, daily_at_minute=540)
    await saved(w)
    await w.store.reconcile_deliveries()
    goal = await w.store.get(w.goal.id)
    assert goal.state == "active" and goal.plan[0]["status"] == "open"  # the day is closed
    await set_goal(w, daily_at_minute=None)  # the owner turns "once a day" off
    await w.store.reconcile_deliveries()
    goal = await w.store.get(w.goal.id)
    assert (goal.state, goal.plan[0]["status"]) == ("active", "open")  # day 1's file does not finish the goal


async def test_a_daily_session_the_driver_closes_ends_its_day_for_delivery(runner_env, tmp_path):  # noqa: F811
    from sqlalchemy import select
    from test_goals_driver import _finish

    w = await world(runner_env, tmp_path)
    plan = [*PLAN, {"id": "s3", "text": "Review", "status": "open"}]
    await set_goal(w, delivery_rule=RULE, plan=plan, daily_at_minute=540)
    await saved(w)
    await w.store.reconcile_deliveries()
    assert (await w.store.get(w.goal.id)).plan[1]["status"] == "closed"  # Other plan steps remain open.
    await _finish(w, w.root)  # the chain ends with the day unconfirmed
    await w.driver.tick()
    assert (await w.store.sessions(w.goal.id))[-1].ended_at
    goal = await w.store.get(w.goal.id)
    assert [step["status"] for step in goal.plan] == ["open", "open", "open"]  # the next day delivers its own file
    async with w.db.session() as s:
        assert (await s.scalar(select(TelegramDelivery.day_closed).where(TelegramDelivery.goal_id == goal.id)))


async def test_a_one_off_goal_reads_its_newest_receipt(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, delivery_rule=RULE, plan=PLAN)
    await saved(w, state="refused", producer_root_id=uuid4())  # an older attempt, refused
    await saved(w)
    await w.store.reconcile_deliveries()
    assert (await w.store.get(w.goal.id)).state == "done"


async def test_an_unconfirmed_upload_of_a_day_the_driver_closes_waits_for_the_owner(runner_env, tmp_path):  # noqa: F811
    from test_goals_driver import _finish

    w = await world(runner_env, tmp_path)
    await set_goal(w, delivery_rule=RULE, plan=PLAN, daily_at_minute=540)
    await saved(w, state="unknown")  # Telegram may have the file
    await _finish(w, w.root)  # the chain ends within the grace period
    await w.driver.tick()
    assert (await w.store.sessions(w.goal.id))[-1].ended_at
    async with w.db.session() as s:
        await s.execute(
            update(TelegramDelivery)
            .where(TelegramDelivery.goal_id == w.goal.id)
            .values(updated_at=datetime.now(UTC) - timedelta(days=1))
        )
        await s.commit()
    await set_goal(w, next_wake_at=datetime.now(UTC))  # the next day is due
    await w.driver.tick()
    goal = await w.store.get(w.goal.id)
    assert (goal.state, goal.pause_reason) == ("paused", "waiting_for_owner")
    assert len(await w.store.sessions(goal.id)) == 1  # no next day before the owner checks the destination
    await w.store.confirm_done(goal.id, actor="owner")  # the owner checked: the day closes, the upload is resolved
    await w.store.reconcile_deliveries()
    assert (await w.store.get(goal.id)).state == "active"


async def test_a_task_that_waits_on_another_holds_the_goal_open(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_assign import assign, finish, runs, tools

    w = await world(runner_env, tmp_path)
    await set_goal(w, delivery_rule=RULE, plan=PLAN)
    await assign(w)
    await assign(w, member="Bo", after=[1], on=tools(w, arrival_n=2))
    await finish(w, (await runs(w))[0])  # task 1 is done, task 2 has not started
    await saved(w)
    await w.store.reconcile_deliveries()
    goal = await w.store.get(w.goal.id)
    assert goal.state == "active" and goal.plan[1]["status"] == "closed"


async def test_a_finished_daily_goal_blocks_the_waiting_tasks_of_its_session(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_assign import assign, rows, tools

    w = await world(runner_env, tmp_path)
    await set_goal(w, daily_at_minute=540)
    await assign(w)
    await assign(w, member="Bo", after=[1], on=tools(w, arrival_n=2))
    assert [r.not_started for r in await rows(w)] == [None, "waiting"]
    await w.store.finish_goal(w.goal.id, actor="owner")
    assert [r.not_started for r in await rows(w)] == [None, "blocked"]


async def test_a_late_outcome_of_a_closed_day_is_used_once_the_goal_stops_daily(runner_env, tmp_path):  # noqa: F811
    from test_goals_driver import _finish

    w = await world(runner_env, tmp_path, goals_pacing_enabled=True, goals_timezone="UTC")
    plan = [{"id": "s2", "text": "Deliver", "status": "open"}]
    await set_goal(w, delivery_rule={**RULE, "required_steps": []}, plan=plan, daily_at_minute=540)
    await saved(w, state="unknown")
    await _finish(w, w.root)
    await w.driver.tick()  # the driver closes the day: the unknown receipt waits, unused
    async with w.db.session() as s:  # Telegram's answer arrives late: the file was sent
        await s.execute(
            update(TelegramDelivery)
            .where(TelegramDelivery.goal_id == w.goal.id)
            .values(state="sent", message_id=27, sent_at=datetime.now(UTC))
        )
        await s.commit()
    await w.store.change_sessions(w.goal.id, changes={"daily_at_minute": None}, actor="owner")
    await w.store.reconcile_deliveries()
    goal = await w.store.get(w.goal.id)
    assert (goal.state, goal.plan[0]["status"]) == ("active", "open")  # the old day's file does not finish the goal
