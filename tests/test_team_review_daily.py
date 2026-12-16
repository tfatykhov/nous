"""A team goal that runs every day with the owner's review on (slice c, decision 65de7f90): its work of a day carries
across that day's sessions while it is fixed and not passed (a held day waits for the owner), and at the day's end an
open or held day is recorded once as not confirmed, with one owner notice; a confirmed day is not."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import goal_row, inbox, journal, reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from test_team_review_runs import cycle_now, ready

from nous.goals import pacing, review_flow, review_runs
from nous.goals.driver import GoalDriver
from nous.storage.models import Goal, GoalReviewCycle, GoalSession

pytestmark = pytest.mark.postgres_only
ENDED = {"ended_at": datetime.now(UTC), "outcome": "step_closed"}


async def daily(runner_env, tmp_path, day: date):  # noqa: F811
    """``ready`` (its reviewer running) as a goal that runs every day, paced in UTC, with its session and cycle of
    ``day``."""
    w = await ready(runner_env, tmp_path)
    w.env.settings.goals_pacing_enabled = True
    w.env.settings.goals_timezone = "UTC"
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(daily_at_minute=0))
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(sched_date=day))
        await s.execute(update(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id).values(sched_date=day))
        await s.commit()
    return w


async def hold(w, reason: str = "reviewer_unavailable") -> None:
    async with w.db.session() as s:
        await s.execute(
            update(GoalReviewCycle)
            .where(GoalReviewCycle.goal_id == w.goal.id)
            .values(state="held", hold_reason=reason)
        )
        await s.commit()


async def end_session(w):
    """The open session ends (``GoalDriver._end``); returns the goal's next wake and the end of the session's day."""
    driver = GoalDriver(w.db, w.env.settings, w.env.heart, w.store, None)
    async with w.db.session() as s:
        goal = await s.get(Goal, w.goal.id, with_for_update=True)
        row = await s.get(GoalSession, w.row.id)
        values = {"outcome": "step_closed", "spent": 0, "steps": 0, "summary": None}
        assert await driver._end(s, goal, row, datetime.now(UTC), **values)
        await s.commit()
    tz = pacing.zone(w.env.settings)
    return (await goal_row(w, w.goal)).next_wake_at, pacing.wake_after_close(row.started_at, tz, 0)


async def test_todays_work_under_fixing_wakes_again_today_and_a_held_day_waits(runner_env, tmp_path):  # noqa: F811
    today = datetime.now(UTC).date()
    w = await daily(runner_env, tmp_path, today)
    async with w.db.session() as s:
        goal = await s.get(Goal, w.goal.id)
        assert await review_flow.fixing_today(s, w.env.settings, goal, today)
        assert not await review_flow.fixing_today(s, w.env.settings, goal, today - timedelta(days=1))
    wake, midnight = await end_session(w)
    interval = timedelta(seconds=(await goal_row(w, w.goal)).min_interval_seconds)
    if datetime.now(UTC) + interval >= midnight:
        pytest.skip("too near the day's end for a wake today")
    assert wake < midnight  # again today, at the interval
    async with w.db.session() as s:  # a held day: the hold waits for the owner, no wake today
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(ended_at=None, outcome=None))
        await s.commit()
    await hold(w)
    wake, midnight = await end_session(w)
    assert wake is None or wake >= midnight
    w.env.settings._goal_review_enabled = False
    async with w.db.session() as s:
        assert not await review_flow.fixing_today(s, w.env.settings, await s.get(Goal, w.goal.id), today)


async def test_a_past_day_open_or_held_is_recorded_once_and_the_goal_runs_on(runner_env, tmp_path):  # noqa: F811
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    w = await daily(runner_env, tmp_path, yesterday)
    await hold(w)
    assert await review_runs.close_past_days(w.db, w.env.settings, w.store) == 0  # its session still runs
    async with w.db.session() as s:
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(**ENDED))
        await s.commit()
    before = (await goal_row(w, w.goal)).state
    assert await review_runs.close_past_days(w.db, w.env.settings, w.store) == 1
    assert await review_runs.close_past_days(w.db, w.env.settings, w.store) == 0
    async with w.db.session() as s:
        cycle = await s.scalar(select(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id))
    assert (cycle.state, cycle.current) == ("closed", False)
    day = f"{yesterday:%Y-%m-%d}"
    lines = [r.text for r in await journal(w, w.goal, "state") if r.text.startswith(f"Day {day} was not confirmed")]
    assert lines == [f"Day {day} was not confirmed: the review could not be run."]
    told = [m for m in await inbox(w) if f"day {day} was not confirmed" in m.title]
    assert len(told) == 1 and "it broke" not in told[0].body
    assert (await goal_row(w, w.goal)).state == before  # no pause is cleared or made
    assert await cycle_now(w) is None  # yesterday's verdict is no cycle of today


async def test_a_held_day_whose_hold_was_told_gets_its_journal_line_and_no_second_message(
    runner_env, tmp_path  # noqa: F811
):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    w = await daily(runner_env, tmp_path, yesterday)
    await hold(w)
    async with w.db.session() as s:
        await s.execute(update(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id).values(notice_sent=True))
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(**ENDED))
        await s.commit()
    assert await review_runs.close_past_days(w.db, w.env.settings, w.store) == 1
    day = f"{yesterday:%Y-%m-%d}"
    assert any(r.text.startswith(f"Day {day} was not confirmed") for r in await journal(w, w.goal, "state"))
    assert [m for m in await inbox(w) if "was not confirmed" in m.title] == []  # the hold's notice was the day's one


async def test_the_owners_confirm_clears_its_own_day_only(runner_env, tmp_path):  # noqa: F811
    today = datetime.now(UTC).date()
    w = await daily(runner_env, tmp_path, today)
    async with w.db.session() as s:  # a late confirm of an earlier day never clears today's cycle
        goal = await s.get(Goal, w.goal.id, with_for_update=True)
        await review_flow.clear_day(s, goal, today - timedelta(days=1), datetime.now(UTC))
        await s.commit()
    assert (await cycle_now(w)).state == "open"
    async with w.db.session() as s:  # the lead claimed today; the owner confirms it
        await s.execute(
            update(Goal).where(Goal.id == w.goal.id).values(state="paused", pause_reason="waiting_for_owner")
        )
        await s.commit()
    await w.store.confirm_done(w.goal.id, actor="owner")
    assert (await cycle_now(w)).state == "cleared"


async def test_a_confirmed_day_is_not_recorded_at_midnight(runner_env, tmp_path):  # noqa: F811
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    w = await daily(runner_env, tmp_path, yesterday)
    async with w.db.session() as s:
        goal = await s.get(Goal, w.goal.id, with_for_update=True)
        await review_flow.clear_day(s, goal, yesterday, datetime.now(UTC))
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(**ENDED))
        await s.commit()
    assert (await cycle_now(w)).state == "cleared"
    assert await review_runs.close_past_days(w.db, w.env.settings, w.store) == 0


async def test_a_second_session_today_is_let_through_only_while_the_day_is_fixed(runner_env, tmp_path):  # noqa: F811
    w = await daily(runner_env, tmp_path, datetime.now(UTC).date())
    driver = GoalDriver(w.db, w.env.settings, w.env.heart, w.store, None)

    async def held() -> str | None:
        async with w.db.session() as s:
            goal = await s.get(Goal, w.goal.id)
            return await driver._held_by_limits(s, goal, datetime.now(UTC), trigger="timer")

    assert await held() != pacing.DAY_SESSIONS  # today's session started; the work goes on
    await hold(w)
    assert await held() == pacing.DAY_SESSIONS
