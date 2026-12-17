"""The finish of a team goal with the owner's review on (slice c, decision 65de7f90): a done claim needs the work's
current PASS and is recorded under it, and both automatic finishes need that PASS and a claim made under it. Off, the
claim is today's, with a journal line. A hold tells the owner once, in the harness's words."""

from __future__ import annotations

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import goal_row, inbox, journal, reset_goal_report_channel  # noqa: F401
from sqlalchemy import delete, select, update
from test_goal_teams_assign import assign, tools, world
from test_team_review_ready import SUMMARY, finish_runs, out_file
from test_team_review_runs import SKILL_TEXT, TEXT, answer, cycle_now, ready, reviews, turns

from nous.goals import review_flow, review_runs
from nous.goals.review_contract import ReviewActionRefused
from nous.goals.review_service import GoalReviewService
from nous.goals.tools import GoalSessionRef, make_goal_tools
from nous.heart.schemas import ProcedureInput
from nous.storage.models import Goal, GoalJournal, GoalReviewCycle, GoalSession, ResultInbox

pytestmark = pytest.mark.postgres_only

APPROVE = {"verdict": "approve"}
AGREE = {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}


def note(w):
    ref = GoalSessionRef(w.goal.id, w.row.id, w.row.n, w.root.id, w.row.started_at, team=True)
    return make_goal_tools(w.db, w.env.settings, w.store, ref)["goal_note"][1]


async def built(runner_env, tmp_path):  # noqa: F811
    """A team goal whose one task finished with prices.csv, not yet declared ready."""
    w = await world(runner_env, tmp_path)
    said, error = await assign(w)
    assert not error, said
    out_file(w, 1, "prices.csv", TEXT)
    await finish_runs(w)
    return w


async def passed(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await answer(w, APPROVE)
    assert await answer(w, AGREE) == "pass"
    return w


async def give_up(w) -> str | None:
    """The live review's step kept failing: held as reviewer_unavailable, its running role cancelled."""
    [row] = (await reviews(w))[-1:]
    running = next(turn for turn in await turns(w) if turn.state == "running")
    return await review_runs.give_up(
        w.db, w.env.settings, w.env.heart, w.store, w.goal.id, "it broke", review_id=row.id, run_id=running.run_id
    )


async def problem(w) -> str | None:
    async with w.db.session() as s:
        goal = await s.get(Goal, w.goal.id)
        row = await s.get(GoalSession, w.row.id)
        return await review_flow.finish_problem(s, w.env.settings, goal, row)


async def test_a_claim_before_the_pass_is_refused_and_records_nothing(runner_env, tmp_path):  # noqa: F811
    w = await built(runner_env, tmp_path)  # finished, never declared ready
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert error and "has not passed its review" in said and "nothing was claimed" in said, said
    assert await journal(w, w.goal, "done_claim") == []
    assert (await goal_row(w, w.goal)).state == "active"


async def test_a_claim_after_the_pass_is_recorded_under_it_and_lets_the_harness_finish(
    runner_env,  # noqa: F811
    tmp_path,
):
    w = await passed(runner_env, tmp_path)
    assert await problem(w) == "the lead has not claimed done since the review passed"
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert not error, said
    [claim] = await journal(w, w.goal, "done_claim")
    [row] = await reviews(w)
    assert claim.evidence == [f"{review_flow.REVIEW_REF}{row.id}"]
    assert await problem(w) is None


async def test_new_work_after_the_pass_refuses_the_claim_and_both_finishes(runner_env, tmp_path):  # noqa: F811
    w = await passed(runner_env, tmp_path)
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert not error, said
    async with w.db.session() as s:  # the owner's claim-wait would refuse a new task: as if resumed
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(state="active", pause_reason=None))
        await s.commit()
    more = tools(w, arrival_n=2)
    said, error = await assign(w, on=more, title="One more table", brief="One more table", done_when="It is there")
    assert not error, said
    assert "changed" in (await problem(w) or ""), said
    await finish_runs(w)
    said, error = await note(w)(kind="done_claim", text="Done again.")
    assert error and "call ready_for_review again" in said, said


async def test_a_held_review_refuses_the_claim_and_tells_the_owner_once(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    assert await give_up(w) == "held: reviewer_unavailable"
    cycle = await cycle_now(w)
    assert cycle.state == "held"
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert error and "held for the owner" in said, said
    assert cycle.notice_sent
    [message] = await inbox(w, source_id=cycle.notice_key)
    assert "is held" in message.body and "the review could not be run" in message.body
    assert "it broke" not in message.body  # the harness's words only
    assert await review_runs.send_notices(w.db, w.env.settings) == 0
    assert len(await inbox(w, source_id=cycle.notice_key)) == 1


async def test_an_unsent_notice_is_sent_by_the_sweep_once(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await give_up(w)
    cycle = await cycle_now(w)
    async with w.db.session() as s:  # as if no channel was there at the hold
        where = (GoalReviewCycle.goal_id == w.goal.id, GoalReviewCycle.n == cycle.n)
        await s.execute(update(GoalReviewCycle).where(*where).values(notice_sent=False))
        await s.commit()
    await review_runs.send_notices(w.db, w.env.settings)
    assert (await cycle_now(w)).notice_sent and len(await inbox(w, source_id=cycle.notice_key)) == 1


async def test_with_the_review_off_a_claim_is_todays_with_a_journal_line(runner_env, tmp_path):  # noqa: F811
    w = await built(runner_env, tmp_path)
    w.env.settings._goal_review_enabled = False
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert not error, said
    [claim] = await journal(w, w.goal, "done_claim")
    assert claim.evidence == []
    assert any("was not reviewed" in row.text for row in await journal(w, w.goal, "state"))
    assert await problem(w) is None  # off: the finishes are today's
    w.env.settings._goal_review_enabled = True  # on again, mid-wait: the claim made off finishes nothing
    assert await problem(w) is not None


async def test_yesterdays_pass_is_no_pass_today(runner_env, tmp_path):  # noqa: F811
    from datetime import date

    w = await passed(runner_env, tmp_path)
    async with w.db.session() as s:  # the goal runs every day, and its cycle was yesterday's
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(daily_at_minute=9 * 60))
        await s.execute(
            update(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id).values(sched_date=date(2000, 1, 1))
        )
        await s.commit()
    async with w.db.session() as s:
        goal = await s.get(Goal, w.goal.id)
        row = await s.get(GoalSession, w.row.id)
        latest, why = await review_flow.current_pass(s, w.env.settings, goal, row)
    assert latest is None and why == review_flow.NOT_REVIEWED


async def test_the_goal_note_tells_a_lead_the_order_only_while_the_review_is_on(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    ref = GoalSessionRef(w.goal.id, w.row.id, w.row.n, w.root.id, w.row.started_at, team=True)
    on = make_goal_tools(w.db, w.env.settings, w.store, ref)["goal_note"][0]["description"]
    assert "call ready_for_review" in on and "pushed to a work branch, not merged" in on
    w.env.settings._goal_review_enabled = False
    off = make_goal_tools(w.db, w.env.settings, w.store, ref)["goal_note"][0]["description"]
    assert "ready_for_review" not in off


async def test_a_delivery_receipt_finishes_only_after_a_claim_under_the_pass(runner_env, tmp_path):  # noqa: F811
    import uuid
    from datetime import UTC, datetime

    from nous.storage.models import TelegramDelivery

    w = await passed(runner_env, tmp_path)
    rule = {"step_id": "s1", "required_steps": [], "artifact_path": "tasks/1/out/prices.csv", "chat_id": "-123"}
    async with w.db.session() as s:
        plan = [{"id": "s1", "text": "Send the prices", "status": "open"}]
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(delivery_rule=rule, plan=plan))
        s.add(
            TelegramDelivery(
                goal_id=w.goal.id,
                agent_id=w.agent,
                step_id="s1",
                path=rule["artifact_path"],
                producer_root_id=w.root.id,
                chat_id="-123",
                sha256="a" * 64,
                attempt_id=uuid.uuid4(),
                state="sent",
                message_id=7,
                sent_at=datetime.now(UTC),
            )
        )
        await s.commit()
    said = await w.store.verify_delivery(w.goal.id)
    assert "the goal's words changed after the work was frozen" in said, said  # the rule is part of the intent
    said, error = await tools(w, arrival_n=2).ready_for_review(summary=SUMMARY, outputs=[w.rel])
    assert not error, said
    await answer(w, APPROVE)
    assert await answer(w, AGREE) == "pass"
    said = await w.store.verify_delivery(w.goal.id)  # the send came first: no claim under the pass yet
    assert "does not finish yet: the lead has not claimed done since the review passed" in said, said
    goal = await goal_row(w, w.goal)
    assert goal.state == "active" and goal.plan[0]["status"] == "open"
    said, error = await note(w)(kind="done_claim", text="Sent.")  # the claim checks the delivery itself
    assert not error and said.startswith("Completed automatically"), said
    assert (await goal_row(w, w.goal)).state == "done"


async def test_the_drivers_tick_moves_a_review_and_tells_a_hold_after_a_restart(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """What a crash leaves (a role's run ended with nobody to read it, a hold whose notice was not written) the next
    tick after a boot heals: ``advance_reviews`` reads the run and writes the notice."""
    import test_team_review_runs

    from nous.goals.driver import GoalDriver

    w = await ready(runner_env, tmp_path)
    driver = GoalDriver(w.db, w.env.settings, w.env.heart, w.store, None)
    monkeypatch.setattr(test_team_review_runs, "step", lambda _w: driver.advance_reviews())
    assert await answer(w, APPROVE) == 1
    assert await answer(w, AGREE) == 1
    [row] = await reviews(w)
    assert row.state == "pass"

    held = await ready(runner_env, tmp_path / "held")
    await give_up(held)
    cycle = await cycle_now(held)
    async with held.db.session() as s:  # as if the process stopped before the notice was written
        where = (GoalReviewCycle.goal_id == held.goal.id, GoalReviewCycle.n == cycle.n)
        await s.execute(update(GoalReviewCycle).where(*where).values(notice_sent=False))
        await s.execute(delete(ResultInbox).where(ResultInbox.source_id == cycle.notice_key))
        await s.commit()
    assert await inbox(held, source_id=cycle.notice_key) == []
    await GoalDriver(held.db, held.env.settings, held.env.heart, held.store, None).advance_reviews()
    assert (await cycle_now(held)).notice_sent and len(await inbox(held, source_id=cycle.notice_key)) == 1


async def test_the_owner_confirming_a_held_goal_finishes_it_and_the_cycle_stays_held(
    runner_env,  # noqa: F811
    tmp_path,
):
    w = await ready(runner_env, tmp_path)
    await give_up(w)
    assert (await goal_row(w, w.goal)).pause_reason == "waiting_for_owner"
    await w.store.confirm_done(w.goal.id, actor="owner")
    assert (await goal_row(w, w.goal)).state == "done"
    cycle = await cycle_now(w)
    assert cycle.state == "held"
    service = GoalReviewService(w.db, w.env.settings, w.store)
    shown = (await service.view(w.agent, str(w.goal.id)))["cycle"]
    assert (shown["phase"], shown["held_reason"]) == ("held", "reviewer_unavailable")  # the history stays shown
    assert shown["can_restart"] is False  # the goal is done: Restart fixing would be refused
    with pytest.raises(ReviewActionRefused):
        await service.restart_fixing(w.agent, str(w.goal.id), n=cycle.n, version=cycle.version, actor="owner")


async def test_a_resume_never_releases_a_hold(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await give_up(w)
    await w.store.resume(w.goal.id, actor="owner")
    assert (await goal_row(w, w.goal)).state == "active" and (await cycle_now(w)).state == "held"
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert error and "held for the owner" in said, said
    said, error = await tools(w, arrival_n=2).ready_for_review(summary=SUMMARY, outputs=[w.rel])
    assert error and "held for the owner" in said, said


# ---- Codex round on slice (c): the finish gates ---------------------------------------------------------------------

RULE = {"step_id": "s1", "required_steps": [], "artifact_path": "tasks/1/out/prices.csv", "chat_id": "-123"}


async def passed_with_rule(runner_env, tmp_path):  # noqa: F811
    """``passed``, with the owner's delivery rule set before the review (the rule is part of its intent)."""
    w = await passed(runner_env, tmp_path)
    async with w.db.session() as s:
        plan = [{"id": "s1", "text": "Send the prices", "status": "open"}]
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(delivery_rule=RULE, plan=plan))
        await s.commit()
    said, error = await tools(w, arrival_n=2).ready_for_review(summary=SUMMARY, outputs=[w.rel])
    assert not error, said
    await answer(w, APPROVE)
    assert await answer(w, AGREE) == "pass"
    return w


async def add_receipt(w) -> None:
    import uuid
    from datetime import UTC, datetime

    from nous.storage.models import TelegramDelivery

    async with w.db.session() as s:
        s.add(
            TelegramDelivery(
                goal_id=w.goal.id,
                agent_id=w.agent,
                step_id="s1",
                path=RULE["artifact_path"],
                producer_root_id=w.root.id,
                chat_id="-123",
                sha256="a" * 64,
                attempt_id=uuid.uuid4(),
                state="sent",
                message_id=7,
                sent_at=datetime.now(UTC),
            )
        )
        await s.commit()


async def set_day(w, day) -> None:
    """The goal runs every day; its open session and its review cycle are of ``day``."""
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(daily_at_minute=0))
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(sched_date=day))
        await s.execute(update(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id).values(sched_date=day))
        await s.commit()


async def test_after_midnight_yesterdays_pass_finishes_nothing(runner_env, tmp_path):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from nous.goals import pacing

    w = await passed_with_rule(runner_env, tmp_path)
    today = pacing.session_day(w.env.settings, datetime.now(UTC))
    await set_day(w, today)
    said, error = await note(w)(kind="done_claim", text="Ready to send.")  # under today's PASS
    assert not error and "delivery" in said, said
    async with w.db.session() as s:  # a cleared day (confirmed) is no PASS for more work
        await s.execute(update(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id).values(state="cleared"))
        await s.commit()
    async with w.db.session() as s:
        goal, row = await s.get(Goal, w.goal.id), await s.get(GoalSession, w.row.id)
        assert (await review_flow.current_pass(s, w.env.settings, goal, row))[0] is None
        await s.execute(update(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id).values(state="open"))
        await s.commit()
    await set_day(w, today - timedelta(days=1))  # midnight passed: the session and the cycle are yesterday's
    await add_receipt(w)
    said = await w.store.verify_delivery(w.goal.id)  # the receipt's finish
    assert "does not finish yet: the day of this work is over" in said, said
    assert (await goal_row(w, w.goal)).state == "active"
    said, error = await note(w)(kind="done_claim", text="Sent.")  # the claim
    assert error and "the day of this work is over" in said, said
    deliver = {"on": tools(w, arrival_n=3), "member": "Uploader", "title": "Upload it", "purpose": "delivery"}
    said, error = await assign(w, **deliver)  # the delivery's bind
    assert error and "deliver after the review passes: the day of this work is over" in said, said


async def test_work_given_out_while_off_needs_a_review_when_on_again(runner_env, tmp_path):  # noqa: F811
    w = await passed(runner_env, tmp_path)
    w.env.settings._goal_review_enabled = False
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="More prices")
    assert not error, said
    n = int(said.split()[1].rstrip(","))
    out_file(w, n, "more.csv", "kettle,9.99\n")
    await finish_runs(w)
    w.env.settings._goal_review_enabled = True
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert error and "given out while the owner's review was off" in said, said
    assert await journal(w, w.goal, "done_claim") == []
    async with w.db.session() as s:  # the receipt's reconciliation reads the same rule, open session or none
        goal = await s.get(Goal, w.goal.id)
        assert await review_flow.finish_problem(s, w.env.settings, goal, None) == review_flow.UNREVIEWED_WORK
    said, error = await tools(w, arrival_n=3).ready_for_review(summary=SUMMARY, outputs=[w.rel])
    assert not error, said  # the next candidate takes the task in, for a fresh review
    assert [r.state for r in await reviews(w)][-1] != "pass" and len(await reviews(w)) == 2


async def test_a_check_finishes_only_the_claim_it_confirmed_under_its_own_pass(runner_env, tmp_path):  # noqa: F811
    w = await passed(runner_env, tmp_path)
    said, error = await note(w)(kind="done_claim", text="Claim A.")  # under the PASS: evidence names the review
    assert not error, said
    await w.store.resume(w.goal.id, actor="owner")
    w.env.settings._goal_review_enabled = False
    said, error = await note(w)(kind="done_claim", text="Claim B.")  # off: no review named
    assert not error, said
    w.env.settings._goal_review_enabled = True  # on before the check of B commits
    a, b = await journal(w, w.goal, "done_claim")
    assert a.evidence and not b.evidence
    assert not await w.store.finish_confirmed(w.goal.id, w.row.id, note="B was confirmed.", claim_seq=b.seq)
    assert not await w.store.finish_confirmed(w.goal.id, w.row.id, note="A was confirmed.", claim_seq=a.seq)
    async with w.db.session() as s:  # a receipt reads the latest claim: B, which A does not authorize
        goal, row = await s.get(Goal, w.goal.id), await s.get(GoalSession, w.row.id)
        assert await review_flow.finish_problem(s, w.env.settings, goal, row) is not None
    assert (await goal_row(w, w.goal)).state == "paused"


async def test_a_late_claim_after_the_session_ended_is_refused_on_audited_off_and_a_late_note_is_kept(
    runner_env,  # noqa: F811
    tmp_path,
):
    from datetime import UTC, datetime

    w = await passed(runner_env, tmp_path)
    async with w.db.session() as s:
        ended = {"ended_at": datetime.now(UTC), "outcome": "step_closed"}
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(**ended))
        await s.commit()
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert error and "has ended" in said and "nothing was claimed" in said, said
    assert await journal(w, w.goal, "done_claim") == []
    said, error = await note(w)(kind="progress", text="Found one more price.")
    assert not error, said
    w.env.settings._goal_review_enabled = False  # off: the late claim is kept as before, with its audit line
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert not error and "changes nothing" in said, said
    [claim] = await journal(w, w.goal, "done_claim")
    audit = [r for r in await journal(w, w.goal, "state") if "was not reviewed" in r.text]
    assert claim.evidence == [] and [r.seq for r in audit] == [claim.seq + 1]


async def test_a_one_off_made_daily_while_its_session_runs_keeps_work_given_out_while_off(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    from datetime import UTC, datetime

    import test_team_review_runs

    from nous.goals import pacing

    async def made_daily(*args, **kwargs):  # the session started one-off (no stored day), then the goal ran daily
        w = await world(*args, **kwargs)
        plan = [{"id": "s1", "text": "Send the prices", "status": "open"}]
        async with w.db.session() as s:
            values = {"daily_at_minute": 0, "delivery_rule": RULE, "plan": plan}
            await s.execute(update(Goal).where(Goal.id == w.goal.id).values(**values))
            await s.commit()
        return w

    monkeypatch.setattr(test_team_review_runs, "world", made_daily)
    w = await ready(runner_env, tmp_path)
    await answer(w, APPROVE)
    assert await answer(w, AGREE) == "pass"
    today = pacing.session_day(w.env.settings, datetime.now(UTC))
    async with w.db.session() as s:
        assert (await s.get(GoalSession, w.row.id)).sched_date is None
    assert (await cycle_now(w)).sched_date == today  # the work bound to today's cycle
    w.env.settings._goal_review_enabled = False
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="More prices")
    assert not error, said
    out_file(w, int(said.split()[1].rstrip(",")), "more.csv", "kettle,9.99\n")
    await finish_runs(w)
    w.env.settings._goal_review_enabled = True
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert error and "given out while the owner's review was off" in said, said
    async with w.db.session() as s:  # the day's scheduling reads the same rule
        assert await review_flow.fixing_today(s, w.env.settings, await s.get(Goal, w.goal.id), today)
    await add_receipt(w)
    said = await w.store.verify_delivery(w.goal.id)  # the receipt's finish
    assert "does not finish yet: work was given out while the owner's review was off" in said, said
    await w.store.reconcile_deliveries()
    assert (await goal_row(w, w.goal)).state == "active"


def flip_on_in_the_last_read(w, monkeypatch) -> None:
    """The owner switches the review on while an automatic finish reads its goal back, its last read before commit."""
    from sqlalchemy.ext.asyncio import AsyncSession

    read = AsyncSession.refresh

    async def refresh(self, *args, **kwargs):
        await read(self, *args, **kwargs)
        w.env.settings._goal_review_enabled = True

    monkeypatch.setattr(AsyncSession, "refresh", refresh)


async def snapshot(w) -> tuple:
    goal = await goal_row(w, w.goal)
    async with w.db.session() as s:
        ended = (await s.get(GoalSession, w.row.id)).ended_at
    return goal.state, goal.pause_reason, goal.plan, ended, [r.seq for r in await journal(w, w.goal)]


@pytest.mark.parametrize("finish", ["a check of the claim", "a receipt", "a receipt that closes its step only"])
async def test_a_finish_made_with_the_review_off_is_not_committed_once_it_is_on(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    finish,
):
    w = await built(runner_env, tmp_path)
    w.env.settings._goal_review_enabled = False
    if finish != "a check of the claim":
        plan = [{"id": "s1", "text": "Send the prices", "status": "open"}]
        async with w.db.session() as s:
            await s.execute(update(Goal).where(Goal.id == w.goal.id).values(delivery_rule=RULE, plan=plan))
            await s.commit()
        await add_receipt(w)

        async def run():
            return await w.store.verify_delivery(w.goal.id)
    else:
        said, error = await note(w)(kind="done_claim", text="All done.")
        assert not error and (await goal_row(w, w.goal)).pause_reason == "waiting_for_owner", said

        async def run():
            return await w.store.finish_confirmed(w.goal.id, w.row.id, note="A check confirmed it.")

    before = await snapshot(w)
    with monkeypatch.context() as m:
        if finish == "a receipt that closes its step only":  # a member's work still runs: the step's own commit

            async def outstanding(*args):
                w.env.settings._goal_review_enabled = True
                return True

            m.setattr(w.store, "_outstanding", outstanding)
        else:
            flip_on_in_the_last_read(w, m)
        said = await run()
    assert said is False or "the owner switched the team review on meanwhile" in said, said
    assert await snapshot(w) == before  # the goal, its session, its plan and its journal: nothing written
    w.env.settings._goal_review_enabled = False  # the next try runs under the rule in force then
    said = await run()
    assert said is True or said.startswith("Completed automatically"), said
    assert (await goal_row(w, w.goal)).state == "done"


@pytest.mark.parametrize("zone", ["America/New_York", None])  # pacing on in New York, or off (UTC)
async def test_midnight_while_a_receipt_is_checked_finishes_nothing(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    zone,
):
    from datetime import UTC, datetime, time, timedelta
    from zoneinfo import ZoneInfo

    from nous.goals import pacing
    from nous.goals import store as goal_store

    w = await passed_with_rule(runner_env, tmp_path)
    w.env.settings.goals_pacing_enabled = zone is not None
    w.env.settings.goals_timezone = zone or "UTC"
    today = pacing.session_day(w.env.settings, datetime.now(UTC))
    await set_day(w, today)
    said, error = await note(w)(kind="done_claim", text="Ready to send.")
    assert not error, said
    await add_receipt(w)
    midnight = datetime.combine(today + timedelta(days=1), time.min, tzinfo=ZoneInfo(zone or "UTC"))

    def clock(at):
        async def read(s):
            return at

        return read

    before = await snapshot(w)
    monkeypatch.setattr(goal_store, "_db_clock", clock(midnight + timedelta(seconds=1)))
    said = await w.store.verify_delivery(w.goal.id)
    assert "does not finish yet: the day of this work is over" in said, said
    assert await snapshot(w) == before
    monkeypatch.setattr(goal_store, "_db_clock", clock(midnight - timedelta(seconds=1)))
    said = await w.store.verify_delivery(w.goal.id)  # a second before midnight: the day closes as it should
    assert said.startswith("Completed automatically"), said
    async with w.db.session() as s:
        assert (await s.get(GoalSession, w.row.id)).ended_at is not None


async def daily_pass_at_the_days_end(runner_env, tmp_path, monkeypatch, zone):  # noqa: F811
    """``passed``, the goal running every day in ``zone`` (None: pacing off, UTC), its session and cycle today's; and
    ``cross(after)``: the database clock the writes read again before their commit, a second before (False) or after
    (True) the day's midnight."""
    from datetime import UTC, datetime, time, timedelta
    from zoneinfo import ZoneInfo

    from nous.goals import pacing
    from nous.goals import store as goal_store

    w = await passed(runner_env, tmp_path)
    w.env.settings.goals_pacing_enabled = zone is not None
    w.env.settings.goals_timezone = zone or "UTC"
    today = pacing.session_day(w.env.settings, datetime.now(UTC))
    await set_day(w, today)
    midnight = datetime.combine(today + timedelta(days=1), time.min, tzinfo=ZoneInfo(zone or "UTC"))

    def cross(after: bool) -> None:
        async def read(s):
            return midnight + timedelta(seconds=1 if after else -1)

        monkeypatch.setattr(goal_store, "_db_clock", read)

    w.cross = cross
    return w


@pytest.mark.parametrize("zone", ["America/New_York", None])
async def test_midnight_while_a_claim_is_checked_claims_nothing(runner_env, tmp_path, monkeypatch, zone):  # noqa: F811
    w = await daily_pass_at_the_days_end(runner_env, tmp_path, monkeypatch, zone)
    before = (await snapshot(w), len(await inbox(w)))
    w.cross(True)
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert error and "the day of this work is over" in said and "nothing was claimed" in said, said
    assert (await snapshot(w), len(await inbox(w))) == before  # no claim, no wait for the owner, no message
    w.cross(False)
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert not error, said
    assert (await goal_row(w, w.goal)).pause_reason == "waiting_for_owner"


@pytest.mark.parametrize("zone", ["America/New_York", None])
@pytest.mark.parametrize("waits", [False, True])
async def test_midnight_while_a_delivery_is_assigned_assigns_nothing(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    zone,
    waits,
):
    from test_goal_teams_assign import rows, runs

    w = await daily_pass_at_the_days_end(runner_env, tmp_path, monkeypatch, zone)
    deliver = {"member": "Uploader", "title": "Upload it", "purpose": "delivery"}
    if waits:  # a delivery that waits for another one still running: written with no run, started later
        said, error = await assign(w, on=tools(w, arrival_n=2), **deliver)
        assert not error, said
        first = int(said.split()[1])  # "Task <n> was given to ..."
        deliver = {**deliver, "member": "Checker", "title": "Check the upload", "after": [first]}
    before = (await snapshot(w), [t.n for t in await rows(w)], [r.id for r in await runs(w)])
    w.cross(True)
    said, error = await assign(w, on=tools(w, arrival_n=3), **deliver)
    assert error and "deliver after the review passes: the day of this work is over" in said, said
    assert (await snapshot(w), [t.n for t in await rows(w)], [r.id for r in await runs(w)]) == before
    w.cross(False)
    said, error = await assign(w, on=tools(w, arrival_n=4), **deliver)
    assert not error and ("waits for task" in said) == waits, said


@pytest.mark.parametrize("flip", [True, False])  # the owner switches the review on meanwhile, or leaves it off
async def test_a_claim_made_with_the_review_off_is_not_committed_once_it_is_on(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    flip,
):
    from nous.goals.tools import GoalTools

    w = await built(runner_env, tmp_path)
    w.env.settings._goal_review_enabled = False
    wait = GoalTools._wait_for_owner

    async def waits(self, *args, **kwargs):  # the claim's owner wait, its last step before the commit
        got = await wait(self, *args, **kwargs)
        w.env.settings._goal_review_enabled = flip
        return got

    monkeypatch.setattr(GoalTools, "_wait_for_owner", waits)
    before = (await snapshot(w), len(await inbox(w)))
    said, error = await note(w)(kind="done_claim", text="All done.")
    if flip:
        assert error and "switched the team review on meanwhile" in said and "nothing was claimed" in said, said
        assert (await snapshot(w), len(await inbox(w))) == before  # no claim, no audit line, no wait, no message
    else:
        assert not error, said
        assert (await goal_row(w, w.goal)).pause_reason == "waiting_for_owner"
        assert any("was not reviewed" in r.text for r in await journal(w, w.goal, "state"))


@pytest.mark.parametrize("flip", [True, False])
@pytest.mark.parametrize("waits", [False, True])
async def test_a_delivery_given_out_with_the_review_off_is_not_committed_once_it_is_on(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    flip,
    waits,
):
    from test_goal_teams_assign import rows, runs

    from nous import team_task

    w = await built(runner_env, tmp_path)
    w.env.settings._goal_review_enabled = False
    deliver = {"member": "Uploader", "title": "Upload it", "purpose": "delivery"}
    if waits:  # a delivery that waits for another one still running: written with no run, started later
        said, error = await assign(w, on=tools(w, arrival_n=2), **deliver)
        assert not error, said
        first = int(said.split()[1])  # "Task <n> was given to ..."
        deliver = {**deliver, "member": "Checker", "title": "Check the upload", "after": [first]}
    copy = team_task.write_copies

    def copies(*args, **kwargs):  # the copy of its inputs, the assignment's last step before its commit
        got = copy(*args, **kwargs)
        w.env.settings._goal_review_enabled = flip
        return got

    monkeypatch.setattr(team_task, "write_copies", copies)
    before = (await snapshot(w), [t.n for t in await rows(w)], [r.id for r in await runs(w)])
    said, error = await assign(w, on=tools(w, arrival_n=3), **deliver)
    if flip:
        assert error and "deliver after the review passes: the owner switched the team review on" in said, said
        assert (await snapshot(w), [t.n for t in await rows(w)], [r.id for r in await runs(w)]) == before
    else:
        assert not error and ("waits for task" in said) == waits, said
        assert len(await rows(w)) == len(before[1]) + 1


SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


async def secret_named(runner_env, tmp_path):  # noqa: F811
    """A team goal whose candidate is a folder with prices.csv and a file whose name holds a key, crossing the 200th
    character of its path, declared ready."""
    w = await world(runner_env, tmp_path)
    w.env.settings._worker_models = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-background")
    await w.env.heart.store_procedure(
        ProcedureInput(name=review_runs.SKILL, description=SKILL_TEXT, core_patterns=["Cite"], tags=["skill"])
    )
    said, error = await assign(w)
    assert not error, said
    w.rel = out_file(w, 1, "data/prices.csv", TEXT)
    folder = w.rel.rsplit("/", 1)[0] + "/"
    w.leaky = out_file(w, 1, "data/" + "f" * (189 - len(folder)) + "-" + SECRET + ".csv", "a,1\n")
    assert w.leaky.index(SECRET) < 200 < w.leaky.index(SECRET) + len(SECRET)
    await finish_runs(w)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[folder])
    assert not error, said
    return w


async def told(w) -> list[str]:
    """Everything the owner (the goal's journal) and the lead (its results) were told."""
    async with w.db.session() as s:
        said = list(await s.scalars(select(GoalJournal.text).where(GoalJournal.goal_id == w.goal.id)))
        return said + list(await s.scalars(select(ResultInbox.body).where(ResultInbox.agent_id == w.agent)))


async def test_a_changed_file_is_never_named_when_the_review_goes_stale(runner_env, tmp_path):  # noqa: F811
    w = await secret_named(runner_env, tmp_path)
    out_file(w, 1, w.leaky.split("/out/", 1)[1], "a,2\n")
    assert (await answer(w, APPROVE) or "").startswith("stale")
    shown = await told(w)
    assert [t for t in shown if "frozen file 1 changed" in t], shown
    assert not [t for t in shown if SECRET[:8] in t], shown


async def test_a_changed_file_is_never_named_when_the_claim_is_refused(runner_env, tmp_path):  # noqa: F811
    w = await secret_named(runner_env, tmp_path)
    await answer(w, APPROVE)
    assert await answer(w, AGREE) == "pass"
    out_file(w, 1, w.leaky.split("/out/", 1)[1], "a,2\n")
    said, error = await note(w)(kind="done_claim", text="All done.")
    assert error and "frozen file 1 changed" in said and SECRET[:8] not in said, said
    assert not [t for t in await told(w) if SECRET[:8] in t]
