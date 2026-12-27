"""The team review as the owner sees it (``review_service.GoalReviewService``): the goal's ``review`` field in the
contract's exact shape, and Restart fixing, once, for a held one-off cycle."""

from __future__ import annotations

import asyncio

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from review_contract_fixtures import phase_cycles
from sqlalchemy import select, update
from test_team_review_runs import BUG, answer, cycle_now, goal_now, ready

from nous.api.goal_routes import _review_shape_problem
from nous.goals.review_contract import CycleView, ReviewActionRefused, ReviewView
from nous.goals.review_service import GoalReviewService
from nous.storage.models import Goal, GoalJournal, GoalReview, GoalReviewCycle

pytestmark = pytest.mark.postgres_only


def service(w) -> GoalReviewService:
    return GoalReviewService(w.db, w.env.settings, w.store)


async def view(w) -> dict:
    shown = await service(w).view(w.agent, str(w.goal.id))
    assert _review_shape_problem(shown) is None, shown
    assert set(shown) == set(ReviewView.__annotations__)
    if shown["cycle"] is not None:
        assert set(shown["cycle"]) == set(CycleView.__annotations__) == set(phase_cycles()["building"])
        for name in ("n", "version", "generation", "round"):
            assert type(shown["cycle"][name]) is int
    return shown


async def fail_twice(w, *, with_note=False) -> None:
    finding = {"id": "F1", "severity": "P1", "claim": "wrong price", **{**BUG, "file": w.rel}}
    findings = [finding]
    if with_note:
        findings.append({**finding, "id": "F2", "severity": "P3", "claim": "Typo"})
    for n in range(2):
        if n == 0:
            await answer(w, {"verdict": "findings", "findings": findings})
            await answer(w, {"verdicts": [{"id": f["id"], "verdict": "AGREE"} for f in findings]})
        else:  # a check of the fixes: the earlier P1 is E1, answered first; the note is raised again
            still = {"id": "E1", "action": "maintain", "why": "Unchanged", "cite": {**BUG, "file": w.rel}}
            notes = [{**f, "id": "F1"} for f in findings if f["severity"] == "P3"]
            await answer(w, {"verdict": "findings", "findings": notes, "responses": [still]})
            judged = ["E1", *(f["id"] for f in notes)]
            await answer(w, {"verdicts": [{"id": fid, "verdict": "AGREE"} for fid in judged]})
        if (await cycle_now(w)).state == "held":
            return
        async with w.db.session() as s:  # a fix, then the same work ready again (a new candidate after the rev moved)
            await s.execute(update(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id).values(rev=5))
            await s.commit()
        from test_goal_teams_assign import tools
        from test_team_review_ready import SUMMARY

        said, error = await tools(w, arrival_n=9).ready_for_review(summary=SUMMARY, outputs=[w.rel])
        assert not error, said


async def test_the_view_follows_the_cycle_in_the_contracts_shape(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    shown = await view(w)
    assert (shown["enabled"], shown["model"]) == (True, "auto")
    assert {k: shown["cycle"][k] for k in ("n", "phase", "generation", "round", "can_restart")} == {
        "n": 1,
        "phase": "reviewing",
        "generation": 1,
        "round": 0,
        "can_restart": False,
    }
    await fail_twice(w)
    cycle = (await view(w))["cycle"]
    assert (cycle["phase"], cycle["round"], cycle["held_reason"], cycle["can_restart"]) == (
        "held",
        2,
        "two_failed_reviews",
        True,
    )
    assert cycle["findings"] and cycle["findings"][0].startswith("E1 (P1)")  # the fix check's carried F1


async def test_restart_fixing_once_carries_the_findings_and_resumes_the_goal(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await fail_twice(w)
    held = (await view(w))["cycle"]
    with pytest.raises(ReviewActionRefused) as stale:
        await service(w).restart_fixing(w.agent, str(w.goal.id), n=1, version=held["version"] - 1, actor="owner")
    assert stale.value.code == "stale"
    got = await service(w).restart_fixing(w.agent, str(w.goal.id), n=1, version=held["version"], actor="owner")
    assert got == {"n": 2}
    goal = await goal_now(w)
    assert (goal.state, goal.pause_reason) == ("active", None)
    cycle = (await view(w))["cycle"]
    assert (cycle["n"], cycle["phase"], cycle["round"], cycle["can_restart"]) == (2, "building", 0, False)
    assert cycle["findings"][0].startswith("E1 (P1)")
    async with w.db.session() as s:  # held again: a restarted cycle is not restarted twice
        await s.execute(
            update(GoalReviewCycle)
            .where(GoalReviewCycle.goal_id == w.goal.id, GoalReviewCycle.n == 2)
            .values(state="held", hold_reason="unresolved")
        )
        await s.commit()
    again = (await view(w))["cycle"]
    assert again["can_restart"] is False
    with pytest.raises(ReviewActionRefused) as refused:
        await service(w).restart_fixing(w.agent, str(w.goal.id), n=2, version=again["version"], actor="owner")
    assert refused.value.code == "ineligible"


async def _hold(w, n: int, reason: str) -> dict:
    async with w.db.session() as s:
        await s.execute(
            update(GoalReviewCycle)
            .where(GoalReviewCycle.goal_id == w.goal.id, GoalReviewCycle.n == n)
            .values(state="held", hold_reason=reason)
        )
        await s.commit()
    return (await view(w))["cycle"]


async def test_a_hold_of_the_reviews_own_means_restarts_again_without_using_the_one_restart(
    runner_env,  # noqa: F811
    tmp_path,
):
    w = await ready(runner_env, tmp_path)
    for n, reason in ((1, "reviewer_unavailable"), (2, "no_capacity"), (3, "unresolved")):
        held = await _hold(w, n, reason)
        assert (held["n"], held["held_reason"], held["can_restart"]) == (n, reason, True)
        got = await service(w).restart_fixing(w.agent, str(w.goal.id), n=n, version=held["version"], actor="owner")
        assert got == {"n": n + 1}
    held = await _hold(w, 4, "unresolved")  # the one restart of a quality hold is used
    assert held["can_restart"] is False
    with pytest.raises(ReviewActionRefused) as refused:
        await service(w).restart_fixing(w.agent, str(w.goal.id), n=4, version=held["version"], actor="owner")
    assert refused.value.code == "ineligible"
    assert (await _hold(w, 4, "reviewer_unavailable"))["can_restart"] is True  # its own means: still free


async def test_two_restarts_at_once_have_exactly_one_winner(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await fail_twice(w)
    version = (await view(w))["cycle"]["version"]
    results = await asyncio.gather(
        *(service(w).restart_fixing(w.agent, str(w.goal.id), n=1, version=version, actor="owner") for _ in range(2)),
        return_exceptions=True,
    )
    assert sorted(type(r).__name__ for r in results) == ["ReviewActionRefused", "dict"]
    assert next(r for r in results if isinstance(r, ReviewActionRefused)).code == "stale"
    assert (await cycle_now(w)).n == 2


async def test_a_daily_goal_has_no_restart(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await fail_twice(w)
    version = (await view(w))["cycle"]["version"]
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(daily_at_minute=60))
        await s.commit()
    with pytest.raises(ReviewActionRefused) as refused:
        await service(w).restart_fixing(w.agent, str(w.goal.id), n=1, version=version, actor="owner")
    assert refused.value.code == "ineligible"


async def test_no_cycle_shows_none_and_the_live_settings(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_assign import world

    w = await world(runner_env, tmp_path)
    w.env.settings._goal_review_enabled = False
    w.env.settings._goal_review_model = "claude-opus-5-5"
    assert await view(w) == {"enabled": False, "model": "claude-opus-5-5", "cycle": None}


async def test_an_outage_restart_grants_no_fresh_round(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_assign import assign, tools
    from test_team_review_ready import SUMMARY, finish_runs, out_file

    w = await ready(runner_env, tmp_path)
    finding = {"id": "F1", "severity": "P1", "claim": "wrong price", **{**BUG, "file": w.rel}}
    await answer(w, {"verdict": "findings", "findings": [finding]})
    assert await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}) == "findings"  # failure 1
    held = await _hold(w, 1, "reviewer_unavailable")  # then the reviewer could not run
    await service(w).restart_fixing(w.agent, str(w.goal.id), n=1, version=held["version"], actor="owner")
    assert (await view(w))["cycle"]["round"] == 1  # the failure is carried
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Fix the teapot", continues=1)
    assert not error, said
    n = int(said.split()[1].rstrip(","))  # "Task <n> was given to ..."
    fixed = out_file(w, n, "prices.csv", "kettle,9.99\nteapot,18.50\n")  # the restarted cycle's work is the fix
    await finish_runs(w)
    said, error = await tools(w, arrival_n=3).ready_for_review(summary=SUMMARY, outputs=[fixed])
    assert not error, said
    again = {**finding, "file": fixed, "line": 2, "quote": "teapot,18.50"}
    await answer(w, {"verdict": "findings", "findings": [again]})
    assert await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}) == "findings"
    cycle = await cycle_now(w)
    assert (cycle.n, cycle.state, cycle.hold_reason) == (2, "held", "two_failed_reviews")


async def restart(w) -> None:
    held = (await view(w))["cycle"]
    await service(w).restart_fixing(w.agent, str(w.goal.id), n=held["n"], version=held["version"], actor="owner")


async def test_a_restart_keeps_the_work_so_the_same_files_go_to_review_again(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_assign import tools
    from test_team_review_finish import give_up
    from test_team_review_ready import SUMMARY

    w = await ready(runner_env, tmp_path)
    await give_up(w)
    await restart(w)
    said, error = await tools(w, arrival_n=2).ready_for_review(summary=SUMMARY, outputs=[w.rel])
    assert not error, said  # task 1's output is still the work's: no task redone
    assert (await cycle_now(w)).n == 2


async def test_a_task_that_failed_before_a_restart_still_holds_the_work_back(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_assign import tools
    from test_team_review_finish import give_up
    from test_team_review_ready import SUMMARY

    from nous.storage.models import Subtask, TeamTask

    w = await ready(runner_env, tmp_path)
    await give_up(w)
    async with w.db.session() as s:
        run = await s.scalar(
            select(TeamTask.run_id).where(TeamTask.goal_id == w.goal.id, TeamTask.n == 1, TeamTask.purpose == "build")
        )
        await s.execute(update(Subtask).where(Subtask.id == run).values(status="failed", final_outcome="failed"))
        await s.commit()
    await restart(w)
    said, error = await tools(w, arrival_n=2).ready_for_review(summary=SUMMARY, outputs=[])  # a summary alone
    assert error and "task 1 is failed" in said, said


async def test_the_findings_carried_by_a_restart_reach_the_lead_in_the_journal(runner_env, tmp_path):  # noqa: F811
    from goals_support import journal

    w = await ready(runner_env, tmp_path)
    await fail_twice(w)
    await restart(w)
    [row] = [r for r in await journal(w, w.goal, "state") if r.text.startswith("The owner restarted the fixing")]
    assert "Fix these, then call ready_for_review again" in row.text and "wrong price" in row.text


async def test_the_hold_notice_offers_restart_only_while_a_restart_is_allowed(runner_env, tmp_path):  # noqa: F811
    import uuid

    from goals_support import inbox

    from nous.goals import review_runs

    w = await ready(runner_env, tmp_path)

    async def notice(n: int) -> str:
        key = uuid.uuid4()
        async with w.db.session() as s:
            where = (GoalReviewCycle.goal_id == w.goal.id, GoalReviewCycle.n == n)
            await s.execute(update(GoalReviewCycle).where(*where).values(notice_key=key, notice_sent=False))
            await s.commit()
        await review_runs.send_notices(w.db, w.env.settings)
        [message] = await inbox(w, source_id=key)
        return message.body

    await _hold(w, 1, "unresolved")
    assert "Restart fixing" in (first := await notice(1)) and "A reply cannot restart a review" in first
    await restart(w)  # the one restart of a quality hold
    await _hold(w, 2, "unresolved")
    assert "Restart fixing" not in (body := await notice(2)) and "confirm it done or cancel it" in body
    await _hold(w, 2, "reviewer_unavailable")  # its own means: free again
    assert "Restart fixing" in await notice(2)


async def test_restart_never_shows_a_secret_a_finding_quoted(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    key = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    finding = {"id": "F1", "severity": "P1", "file": w.rel, "line": 1, "claim": f"the token {key} is in the file"}
    async with w.db.session() as s:  # the raw verdict, as stored
        await s.execute(update(GoalReview).where(GoalReview.goal_id == w.goal.id).values(verdict={"upheld": [finding]}))
        await s.commit()
    held = await _hold(w, 1, "reviewer_unavailable")
    assert key not in str(held["findings"]) and "[REDACTED_KEY]" in held["findings"][0]
    await service(w).restart_fixing(w.agent, str(w.goal.id), n=1, version=held["version"], actor="owner")
    async with w.db.session() as s:
        said = list(await s.scalars(select(GoalJournal.text).where(GoalJournal.goal_id == w.goal.id)))
    restarted = [t for t in said if t.startswith("The owner restarted the fixing")]
    assert restarted and key not in restarted[0] and "[REDACTED_KEY]" in restarted[0], restarted


async def test_restart_does_not_carry_notes_as_findings(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await fail_twice(w, with_note=True)
    held = (await view(w))["cycle"]
    assert len(held["notes"]) == 1 and "Typo" in held["notes"][0]
    await service(w).restart_fixing(w.agent, str(w.goal.id), n=1, version=held["version"], actor="owner")
    kept = (await view(w))["cycle"]["findings"]
    assert len(kept) == 1 and kept[0].startswith("E1 (P1)")


@pytest.mark.parametrize(("held", "proposal"), [(True, False), (False, False), (True, True)])
async def test_held_review_replaces_plain_asks_but_not_proposals(runner_env, tmp_path, held, proposal):  # noqa: F811
    from f099_support import claim, record, stage

    from nous.brain import continuation
    from nous.storage.models import IntentionArrival, ResultInbox

    w = await ready(runner_env, tmp_path)
    if held:
        await _hold(w, 1, "unresolved")
    await record(w.env, w.root)
    got = await claim(w.env, w.root.id)
    if proposal:
        pid = await stage(w.env, got)
    done = await w.cont._commit(
        got,
        resolution=continuation.Resolution("ask", "Should I restart fixing?", False, 0.8),
        outcome=continuation.OUTCOME_RESOLVED,
    )
    async with w.db.session() as s:
        arrival = await s.get(IntentionArrival, done.arrival_id)
        question = await s.scalar(select(ResultInbox).where(
            ResultInbox.arrival_id == done.arrival_id, ResultInbox.msg_type == continuation.MSG_QUESTION
        ))
        assert arrival.decision == ("drop" if held and not proposal else "ask")
        assert (question is None) == held
        if proposal:
            assert done.proposals[0][0] == pid
    if held:
        assert (await view(w))["cycle"]["can_restart"]
        await restart(w)
        assert (await cycle_now(w)).state == "open"
