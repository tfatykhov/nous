"""A team goal that runs every day with the owner's review on (slice c, decision 65de7f90): its work of a day carries
across that day's sessions while it is fixed and not passed (a held day waits for the owner), and at the day's end an
open or held day is recorded once as not confirmed, with one owner notice; a confirmed day is not."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import goal_row, inbox, journal, reset_goal_report_channel  # noqa: F401
from sqlalchemy import delete, func, select, update
from test_goal_teams_assign import assign, rows, tools
from test_team_review_finish import give_up
from test_team_review_ready import SUMMARY, out_file
from test_team_review_runs import TEXT, cycle_now, ready

from nous.goals import pacing, review_flow, review_runs
from nous.goals.driver import GoalDriver
from nous.goals.review_service import GoalReviewService
from nous.storage.models import Goal, GoalReview, GoalReviewCycle, GoalSession, ResultInbox, TeamTask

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
            update(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id).values(state="held", hold_reason=reason)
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
    runner_env,  # noqa: F811
    tmp_path,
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
    await review_runs.send_notices(w.db, w.env.settings)  # nor a retry of it
    assert [m for m in await inbox(w) if "was not confirmed" in m.title] == []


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


async def test_a_pass_whose_work_changed_keeps_the_day_fixing_and_wakes_today(runner_env, tmp_path):  # noqa: F811
    today = datetime.now(UTC).date()
    w = await daily(runner_env, tmp_path, today)
    rev = (await cycle_now(w)).rev
    async with w.db.session() as s:
        await s.execute(
            update(GoalReview)
            .where(GoalReview.goal_id == w.goal.id)
            .values(state="pass", rev=rev, verdict={}, decided_at=func.now())
        )
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(min_interval_seconds=60))  # near midnight too
        await s.commit()

    async def fixing() -> bool:
        async with w.db.session() as s:
            return await review_flow.fixing_today(s, w.env.settings, await s.get(Goal, w.goal.id), today)

    driver = GoalDriver(w.db, w.env.settings, w.env.heart, w.store, None)

    async def held() -> str | None:
        async with w.db.session() as s:
            return await driver._held_by_limits(s, await s.get(Goal, w.goal.id), datetime.now(UTC), trigger="timer")

    assert not await fixing()  # a current PASS: the day's work is done
    assert await held() == pacing.DAY_SESSIONS
    out_file(w, 1, "prices.csv", "kettle,9.99\nteapot,18.50\n")  # an output changed after the PASS
    assert await fixing() and await held() != pacing.DAY_SESSIONS
    out_file(w, 1, "prices.csv", TEXT)
    assert not await fixing()
    built = (TeamTask.goal_id == w.goal.id, TeamTask.purpose == "build")
    for n, fixes in ((None, True), ((await cycle_now(w)).n, False)):  # work given out while the review was off
        async with w.db.session() as s:
            await s.execute(update(TeamTask).where(*built).values(cycle_n=n))
            await s.commit()
        assert await fixing() is fixes
    async with w.db.session() as s:  # a new build after the PASS (``bump_rev``)
        cycle = await review_flow.current_cycle(s, w.agent, w.goal.id)
        await review_flow.bump_rev(s, cycle, datetime.now(UTC))
        await s.commit()
    assert await fixing()  # the PASS is of other work: the finish gate refuses, so the fixing goes on
    wake, midnight = await end_session(w)
    interval = timedelta(seconds=(await goal_row(w, w.goal)).min_interval_seconds)
    if datetime.now(UTC) + interval >= midnight:
        pytest.skip("too near the day's end for a wake today")
    assert wake < midnight  # again today, not tomorrow


async def no_channel(w, gone: bool) -> None:
    w.env.settings.telegram_chat_id = "" if gone else "42"
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(origin_channel=None if gone else "telegram:42"))
        await s.commit()


def day_lines(rows, day: date) -> list[str]:
    return [r.text for r in rows if f"Day {day:%Y-%m-%d}" in r.text and "not confirmed" in r.text]


async def told(w, day: date) -> list:
    return [m for m in await inbox(w) if f"day {day:%Y-%m-%d} was not confirmed" in m.title]


async def test_a_midnight_notice_with_no_channel_is_sent_once_the_channel_is_back(runner_env, tmp_path):  # noqa: F811
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    w = await daily(runner_env, tmp_path, yesterday)
    async with w.db.session() as s:
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(**ENDED))
        await s.commit()

    async def tick() -> None:  # the driver's order (``advance_reviews``)
        await review_runs.send_notices(w.db, w.env.settings)
        await review_runs.close_past_days(w.db, w.env.settings, w.store)

    await no_channel(w, True)
    await tick()
    await tick()
    assert await told(w, yesterday) == []
    await no_channel(w, False)
    await tick()
    await tick()
    assert len(await told(w, yesterday)) == 1
    assert len(day_lines(await journal(w, w.goal, "state"), yesterday)) == 1


async def waiting(w, day: date, *, ended: bool) -> None:
    """The lead claimed ``day`` done and the goal waits for the owner (``GoalStore.close_unconfirmed_days``)."""
    values = {"started_at": datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=12)}
    async with w.db.session() as s:
        await s.execute(
            update(GoalSession).where(GoalSession.id == w.row.id).values(**values, **(ENDED if ended else {}))
        )
        await s.execute(
            update(Goal)
            .where(Goal.id == w.goal.id)
            .values(state="paused", pause_reason="waiting_for_owner", next_wake_at=None)
        )
        w.store.add_journal_row(
            s, w.goal.id, "state", "Waiting for the owner.", actor="harness", evidence=[f"waiting:{w.row.n}"]
        )
        await s.commit()


@pytest.mark.parametrize("sweep_first", [False, True])
async def test_an_unconfirmed_claimed_day_has_one_line_and_one_notice_whoever_closes_it(
    runner_env,  # noqa: F811
    tmp_path,
    sweep_first,
):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    w = await daily(runner_env, tmp_path, yesterday)
    await waiting(w, yesterday, ended=sweep_first)
    if sweep_first:
        assert await review_runs.close_past_days(w.db, w.env.settings, w.store) == 1
    assert await w.store.close_unconfirmed_days() == 1
    assert await review_runs.close_past_days(w.db, w.env.settings, w.store) == 0
    assert (await goal_row(w, w.goal)).state == "active"
    async with w.db.session() as s:
        cycle = await s.scalar(select(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id))
    assert (cycle.state, cycle.current) == ("closed", False)
    assert len(day_lines(await journal(w, w.goal, "state"), yesterday)) == 1
    assert len(await told(w, yesterday)) == 1


async def test_the_next_days_cycle_made_before_the_sweep_ends_the_old_day_with_its_line_and_notice(
    runner_env,  # noqa: F811
    tmp_path,
):
    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)
    w = await daily(runner_env, tmp_path, yesterday)
    assert await review_runs.close_past_days(w.db, w.env.settings, w.store) == 0  # its session still runs
    async with w.db.session() as s:  # it ends; today's run-now gives out a task before the next sweep
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(**ENDED))
        await s.commit()
    async with w.db.session() as s:
        goal = await s.get(Goal, w.goal.id, with_for_update=True)
        row = await s.get(GoalSession, w.row.id)
        row.sched_date = today  # stands for today's session
        cycle = await review_flow.ensure_cycle(
            s, w.env.settings, w.store, goal, row, opened_by="assignment", now=datetime.now(UTC)
        )
        await s.commit()
    assert cycle.sched_date == today and cycle.current
    assert await review_runs.close_past_days(w.db, w.env.settings, w.store) == 0
    async with w.db.session() as s:
        old = await s.scalar(
            select(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id, GoalReviewCycle.sched_date == yesterday)
        )
    assert (old.state, old.current) == ("closed", False)
    assert len(day_lines(await journal(w, w.goal, "state"), yesterday)) == 1
    assert len(await told(w, yesterday)) == 1


class Late:
    """``db`` with ``act`` run once: after the sweep chose its notices, before it takes a lock (an owner's action
    in between)."""

    def __init__(self, db, act) -> None:
        self.db, self.act, self.calls = db, act, 0

    @asynccontextmanager
    async def session(self):
        self.calls += 1
        if self.calls == 2:
            await self.act()
        async with self.db.session() as s:
            yield s


async def unsent(w, n: int) -> uuid.UUID:
    """Cycle ``n``'s hold notice as if no channel was there: not written, not sent. Returns its key."""
    async with w.db.session() as s:
        where = (GoalReviewCycle.goal_id == w.goal.id, GoalReviewCycle.n == n)
        key = (await s.scalar(select(GoalReviewCycle.notice_key).where(*where))) or uuid.uuid4()
        await s.execute(update(GoalReviewCycle).where(*where).values(notice_key=key, notice_sent=False))
        await s.execute(delete(ResultInbox).where(ResultInbox.source_id == key))
        await s.commit()
    return key


async def closed_day(w, day: date) -> None:
    """A day that closed with its notice not written, behind the cycle under test in the sweep's order."""
    async with w.db.session() as s:
        s.add(
            GoalReviewCycle(
                agent_id=w.agent,
                goal_id=w.goal.id,
                n=99,
                current=False,
                state="closed",
                sched_date=day,
                opened_by="assignment",
                notice_sent=False,
                carried=[],
            )
        )
        await s.commit()


async def test_a_hold_restarted_before_its_notice_is_left_and_the_next_notice_still_goes(
    runner_env,  # noqa: F811
    tmp_path,
):
    w = await ready(runner_env, tmp_path)
    await give_up(w)
    key = await unsent(w, (await cycle_now(w)).n)
    behind = date(2000, 1, 1)
    await closed_day(w, behind)

    async def restart() -> None:
        cycle = await cycle_now(w)
        service = GoalReviewService(w.db, w.env.settings, w.store)
        await service.restart_fixing(w.agent, str(w.goal.id), n=cycle.n, version=cycle.version, actor="owner")

    assert await review_runs.send_notices(Late(w.db, restart), w.env.settings) == 1
    assert (await cycle_now(w)).n == 2  # restarted: cycle 1 superseded
    assert await inbox(w, source_id=key) == []  # its hold is over: no notice of it
    assert len(await told(w, behind)) == 1


async def test_a_day_confirmed_before_its_hold_notice_is_left_and_the_next_notice_still_goes(
    runner_env,  # noqa: F811
    tmp_path,
):
    today = datetime.now(UTC).date()
    w = await daily(runner_env, tmp_path, today)
    await hold(w)
    key = await unsent(w, (await cycle_now(w)).n)
    behind = today - timedelta(days=30)
    await closed_day(w, behind)

    async def confirm() -> None:
        async with w.db.session() as s:
            goal = await s.get(Goal, w.goal.id, with_for_update=True)
            await review_flow.clear_day(s, goal, today, datetime.now(UTC))
            await s.commit()

    assert await review_runs.send_notices(Late(w.db, confirm), w.env.settings) == 1
    assert (await cycle_now(w)).state == "cleared"
    assert await inbox(w, source_id=key) == [] and await told(w, today) == []  # confirmed: nothing to tell
    assert len(await told(w, behind)) == 1


async def test_a_confirmed_day_refuses_new_work_and_its_review_until_the_next_day(runner_env, tmp_path):  # noqa: F811
    today = datetime.now(UTC).date()
    w = await daily(runner_env, tmp_path, today)
    async with w.db.session() as s:  # the owner confirmed today; then Run now
        goal = await s.get(Goal, w.goal.id, with_for_update=True)
        await review_flow.clear_day(s, goal, today, datetime.now(UTC))
        await s.commit()
    given = len(await rows(w))
    nxt = f"{today + timedelta(days=1):%Y-%m-%d}"
    said, error = await assign(
        w, on=tools(w, arrival_n=2), title="One more table", brief="One more table", done_when="It is there"
    )
    assert error and "already confirmed" in said and nxt in said, said
    assert len(await rows(w)) == given  # nothing was given out
    said, error = await tools(w, arrival_n=3).ready_for_review(summary=SUMMARY, outputs=[w.rel])
    assert error and "already confirmed" in said and nxt in said, said
    async with w.db.session() as s:  # the finish gate stays strict: a cleared day is no PASS
        passed, _ = await review_flow.current_pass(s, w.env.settings, await s.get(Goal, w.goal.id), None)
    assert passed is None


async def test_one_notice_that_fails_never_stops_the_ones_after_it(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await give_up(w)
    await unsent(w, (await cycle_now(w)).n)
    behind = date(2000, 1, 1)
    await closed_day(w, behind)

    async def broken(*_args) -> None:
        raise RuntimeError("the hold's notice broke")

    monkeypatch.setattr(review_runs, "tell_hold", broken)
    assert await review_runs.send_notices(w.db, w.env.settings) == 1
    assert len(await told(w, behind)) == 1
    assert not (await cycle_now(w)).notice_sent  # tried again next tick


@pytest.mark.parametrize("ended", [False, True])
async def test_a_zone_change_keeps_the_stored_day_for_the_close_the_count_and_the_next_wake(
    runner_env,  # noqa: F811
    tmp_path,
    ended,
):
    """Codex's restart: a session started at 01:00 UTC is New York's previous day; the zone is now UTC."""
    from test_goals_store import _zone_changed_start

    now, started = _zone_changed_start()
    stored = now.date() - timedelta(days=1)
    w = await daily(runner_env, tmp_path, stored)
    await waiting(w, stored, ended=ended)
    async with w.db.session() as s:
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(started_at=started))
        await s.commit()
    assert await w.store.close_unconfirmed_days() == 1  # the driver's order: the store, then the review sweep
    assert await review_runs.close_past_days(w.db, w.env.settings, w.store) == 0
    goal = await goal_row(w, w.goal)
    assert goal.state == "active" and goal.next_wake_at < pacing.slot(now.date() + timedelta(days=1), 0, UTC)
    assert len(day_lines(await journal(w, w.goal, "state"), stored)) == 1
    assert len(await told(w, stored)) == 1
    driver = GoalDriver(w.db, w.env.settings, w.env.heart, w.store, None)
    async with w.db.session() as s:  # yesterday's session is no session of today's: today may start
        held = await driver._held_by_limits(s, await s.get(Goal, w.goal.id), datetime.now(UTC), trigger="timer")
    assert held != pacing.DAY_SESSIONS


async def test_a_session_kept_across_a_zone_change_wakes_by_its_stored_day(runner_env, tmp_path):  # noqa: F811
    from test_goals_store import _zone_changed_start

    now, started = _zone_changed_start()
    w = await daily(runner_env, tmp_path, now.date() - timedelta(days=1))
    async with w.db.session() as s:
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(started_at=started))
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(min_interval_seconds=60))
        await s.commit()
    if now + timedelta(minutes=5) >= pacing.slot(now.date() + timedelta(days=1), 0, UTC):
        pytest.skip("too near the UTC day's end")
    await hold(w)  # no fixing goes on: only the day's own rule moves the wake
    wake, _ = await end_session(w)
    assert wake < pacing.slot(now.date() + timedelta(days=1), 0, UTC)  # the day after its day is today
