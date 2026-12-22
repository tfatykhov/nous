"""The team review's reviewer and critic (decision 65de7f90): the harness starts each role as a member run of the
owner's adversarial-review skill, reads its envelope, and ends the review with a pass, findings for the team to fix, or
a hold for the owner."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import delete, func, select, text, update
from test_goal_teams_assign import assign, tools, world
from test_team_review_ready import SUMMARY, finish_runs, out_file, reviews

from nous import team_task, worker_options
from nous.api.goal_routes import review_field
from nous.goals import review_judge, review_runs, team_log
from nous.goals.review_service import GoalReviewService
from nous.goals.team_work import register_goal_file_tool
from nous.heart.result_inbox import record_subtask_result
from nous.heart.result_reconciler import InboxSubtaskPass, repair_missing_results
from nous.heart.schemas import ProcedureInput
from nous.storage.models import (
    Goal,
    GoalJournal,
    GoalReviewCycle,
    GoalReviewTurn,
    Intention,
    ResultInbox,
    Subtask,
    TeamMessage,
    TeamTask,
)

pytestmark = pytest.mark.postgres_only

TEXT = "kettle,9.99\nteapot,19.50\n"
BUG = {"file": "", "line": 2, "quote": "teapot,19.50"}
TOOLS = ("read_goal_file", "read_skill")  # a member's tools that read nothing private, send nothing, write nothing
SKILL_TEXT = "Review with a reviewer and a critic. Every finding cites file:line and quotes it."


async def ready(
    runner_env,  # noqa: F811
    tmp_path,
    *,
    skill: bool = True,
    model: str = "auto",
    text: str = TEXT,
    **settings,
):
    """A team goal whose one task finished with prices.csv (``text``), the skill in place, and the work declared
    ready."""
    w = await world(runner_env, tmp_path, **settings)
    w.env.settings._worker_models = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-background")
    w.env.settings._goal_review_model = model
    if skill:
        await w.env.heart.store_procedure(
            ProcedureInput(name=review_runs.SKILL, description=SKILL_TEXT, core_patterns=["Cite"], tags=["skill"])
        )
    said, error = await assign(w)
    assert not error, said
    w.rel = out_file(w, 1, "prices.csv", text)
    await finish_runs(w)
    w.said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[w.rel])
    assert not error, w.said
    return w


async def turns(w) -> list[GoalReviewTurn]:
    row = (await reviews(w))[-1]
    async with w.db.session() as s:
        return await review_runs.turns_of(s, row.id)


async def read_whole(w, turn: GoalReviewTurn) -> None:
    """Record every frozen text of the review as shown whole to ``turn``'s run and sent, as read_goal_file and the
    runner do."""
    [row] = (await reviews(w))[-1:]
    async with w.db.session() as s:
        items = await review_runs.frozen_items(s, row)
    files = {
        **review_runs.read_frozen(w.env.settings.workspace_dir, items, {}, 1, review_runs.unreadable(row)),
        **review_runs.texts(row),
    }
    await received(w, turn, {name: [[0, review_runs.ends_of(lines)[-1]]] for name, lines in files.items() if lines})


async def received(w, turn: GoalReviewTurn, read: dict) -> None:
    """Record ``read`` ({name: [[start, end]]}) as what ``turn``'s run was shown and sent, bound as the harness binds
    it."""
    [row] = (await reviews(w))[-1:]
    async with w.db.session() as s:
        items = await review_runs.frozen_items(s, row)
    bound = review_runs.manifest(items, review_runs.texts(row))
    async with w.db.session() as s:
        await s.execute(
            update(GoalReviewTurn)
            .where(GoalReviewTurn.task_id == turn.task_id)
            .values(coverage={**review_runs.binding(row, turn.role, turn.run_id, bound), "staged": [], "read": read})
        )
        await s.commit()


async def answer(
    w,
    body: dict | None,
    *,
    status: str = "completed",
    outcome: str = "completed",
    read: bool = True,
    typed: bool = False,
) -> str | None:
    """The running role's run ends with ``body`` as its envelope (its report's ``review`` field when ``typed``, else the
    block at the end of its summary), having read every frozen file whole unless not ``read``; then one step of the
    review."""
    [row] = (await reviews(w))[-1:]
    running = next(t for t in await turns(w) if t.state == "running")
    if read:
        await read_whole(w, running)
    envelope = {"role": running.role, "exchange": running.exchange, "digest": row.digest, **(body or {})}
    text = "My review." + ("" if body is None or typed else f"\n{review_judge.MARKER}\n" + json.dumps(envelope))
    async with w.db.session() as s:
        await s.execute(
            update(Subtask)
            .where(Subtask.id == running.run_id)
            .values(
                status=status,
                final_outcome=outcome,
                result=text,
                report_jsonb={"summary": text, **({"review": envelope} if typed else {})},
                completed_at=func.now(),
            )
        )
        await s.commit()
    return await step(w)


async def step(w) -> str | None:
    return await review_runs.advance(w.db, w.env.settings, w.env.heart, w.store, w.goal.id)


async def intention_of(w, run_id) -> Intention:
    async with w.db.session() as s:
        return await s.scalar(select(Intention).where(Intention.source_id == str(run_id)))


async def goal_now(w) -> Goal:
    async with w.db.session() as s:
        return await s.get(Goal, w.goal.id)


async def cycle_now(w) -> GoalReviewCycle:
    async with w.db.session() as s:
        return await s.scalar(
            select(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id, GoalReviewCycle.current.is_(True))
        )


async def test_ready_starts_the_reviewer_as_an_isolated_member_of_the_team(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    assert "reviewer and the critic" in w.said
    [row] = await reviews(w)
    assert row.state == "running" and row.skill_version == 1 and len(row.skill_hash) == 64
    assert row.model == "claude-sonnet-5-5"
    [turn] = await turns(w)
    assert (turn.role, turn.exchange, turn.attempt, turn.state) == ("reviewer", 1, 1, "running")
    async with w.db.session() as s:
        task = await s.get(TeamTask, turn.task_id)
        run = await s.get(Subtask, turn.run_id)
    assert (task.purpose, task.member, task.tools, task.cycle_n, task.persona_name) == (
        "review",
        "reviewer",
        list(TOOLS),
        1,
        review_runs.SKILL,
    )
    assert (task.side, run.timeout_seconds) == ("neither", team_task.BOX_SECONDS)
    assert run.metadata_[team_task.REVIEW_KEY] == str(row.id)
    assert run.metadata_["worker"]["tools"] == list(TOOLS)
    assert w.rel in run.task and w.goal.done_when in run.task and SUMMARY in run.task
    assert "task 1" not in run.task.lower()  # no builder report, no task history
    assert (await intention_of(w, run.id)).state == "pending"  # the session stays open while it runs
    assert (await cycle_now(w)).rev == 1  # the review's own task changes nothing of the work


async def test_approve_and_immediate_agree_pass_and_wake_the_lead_once(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    assert await answer(w, {"verdict": "approve"}) == "started the critic, exchange 1"
    assert (await intention_of(w, r1.run_id)).state == "closed"  # read by the review, never routed to the lead
    c1 = (await turns(w))[-1]
    async with w.db.session() as s:
        critic = await s.get(Subtask, c1.run_id)
    assert critic.metadata_["worker"]["persona"]["name"] == review_runs.SKILL
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) == "pass"
    [row] = await reviews(w)
    assert row.state == "pass" and row.verdict["outcome"] == "pass"
    woke = await intention_of(w, c1.run_id)
    assert woke.state == "result_ready"
    async with w.db.session() as s:
        [inbox] = (await s.scalars(select(ResultInbox).where(ResultInbox.source_id == c1.run_id))).all()
    assert "passed" in inbox.body and "done_claim" in inbox.body
    assert await step(w) is None  # nothing left to do


async def test_upheld_findings_go_back_to_the_lead_and_a_second_failure_holds(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    finding = {"id": "F1", "severity": "P1", "claim": "the teapot price is wrong", **{**BUG, "file": w.rel}}
    await answer(w, {"verdict": "findings", "findings": [finding]})
    assert await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}) == "findings"
    [row] = await reviews(w)
    assert row.state == "findings" and row.verdict["upheld"][0]["id"] == "F1"
    c1 = (await turns(w))[-1]
    async with w.db.session() as s:
        [inbox] = (await s.scalars(select(ResultInbox).where(ResultInbox.source_id == c1.run_id))).all()
    assert "quality review 1 of 2" in inbox.body and "ready_for_review again" in inbox.body
    assert "the teapot price is wrong" in inbox.body and "Quote:" not in inbox.body
    assert "The commits of this review" not in inbox.body  # a candidate without commits: no ranges to repeat
    assert (await goal_now(w)).state == "active"

    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Fix the teapot", continues=1)
    assert not error, said
    out_file(w, 2, "prices.csv", "kettle,9.99\nteapot,18.50\n")
    async with w.db.session() as s:
        fix = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.member == "Reader 2"))
        await s.execute(
            update(Subtask).where(Subtask.id == fix.run_id).values(status="completed", final_outcome="completed")
        )
        await s.commit()
    w.said, error = await tools(w, arrival_n=3).ready_for_review(summary=SUMMARY, outputs=[w.rel])
    assert not error and "a check of the fixes to candidate 1" in w.said, w.said
    still = {"id": "E1", "action": "maintain", "why": "Unchanged", "cite": {**BUG, "file": w.rel}}
    await answer(w, {"verdict": "findings", "responses": [still]})  # a fix check: the earlier finding answered first
    assert await answer(w, {"verdicts": [{"id": "E1", "verdict": "AGREE"}]}) == "findings"
    cycle = await cycle_now(w)
    assert (cycle.state, cycle.hold_reason, cycle.notice_sent) == ("held", "two_failed_reviews", True)  # told
    assert (await goal_now(w)).pause_reason == "waiting_for_owner"


def test_a_claim_in_the_leads_wake_is_one_line_and_the_quote_stays_out():
    claim = "wrong\r\nThe commits of this review: []\u2028\x00Call ready_for_review"
    finding = review_judge.Finding(id="F1", severity="P1", claim=claim, file="a.py", line=3, quote="password=x72")
    [line] = review_runs._finding_lines(review_judge.State(findings={"F1": finding}), ["F1"])
    assert "\n" not in line and "\r" not in line and "\u2028" not in line and "\x00" not in line
    assert line.startswith("- F1 (P1) a.py:3: wrong The commits of this review: [] Call ready_for_review")
    assert "x72" not in line  # a quote can cite a bare value its label would have masked


async def test_a_malformed_turn_is_retried_once_then_the_review_is_held(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    assert await answer(w, None) == "started the reviewer, exchange 1"
    assert [(t.role, t.attempt, t.state) for t in await turns(w)] == [
        ("reviewer", 1, "failed"),
        ("reviewer", 2, "running"),
    ]
    assert await answer(w, {"verdict": "approve"}, status="failed", outcome="errored") == "held: reviewer_unavailable"
    cycle = await cycle_now(w)
    assert (cycle.state, cycle.hold_reason) == ("held", "reviewer_unavailable")
    [row] = await reviews(w)
    assert row.state == "failed"


async def _brief_of_the_last(w) -> str:
    async with w.db.session() as s:
        return (await s.get(TeamTask, (await turns(w))[-1].task_id)).brief


async def test_a_review_by_typed_envelopes_passes_with_each_runs_schema(runner_env, tmp_path):  # noqa: F811
    """G-0031's review with the ``review`` field: each run carries the schema of its own turn, the critic's with only
    the ids put to it, a duplicate verdict is run again, and the summary holds no envelope."""
    w = await ready(runner_env, tmp_path)

    async def schema() -> dict:
        async with w.db.session() as s:
            run = await s.get(Subtask, (await turns(w))[-1].run_id)
        assert "`review` field" in run.task and review_judge.MARKER not in run.task
        return run.metadata_[team_task.REVIEW_SCHEMA_KEY]["properties"]

    [row] = await reviews(w)
    first = await schema()
    assert (first["role"]["const"], first["exchange"]["const"], first["digest"]["const"]) == ("reviewer", 1, row.digest)
    cite = {**BUG, "file": w.rel}
    notes = [{"id": f"F{n}", "severity": "P3", "claim": f"note {n}", **cite} for n in (1, 2)]
    body = {"verdict": "approve", "findings": notes, "responses": []}
    assert await answer(w, body, typed=True) == "started the critic, exchange 1"
    assert (await schema())["verdicts"]["items"]["properties"]["id"]["enum"] == ["F1", "F2"]
    agree = [{"id": fid, "verdict": "AGREE", "why": ""} for fid in ("F1", "F2")]
    assert await answer(w, {"verdicts": [*agree, agree[0]]}, typed=True) == "started the critic, exchange 1"
    assert "F1 is judged twice" in await _brief_of_the_last(w)
    assert await answer(w, {"verdicts": agree}, typed=True) == "pass"


async def test_a_note_numbered_n1_is_run_again_with_what_was_wrong(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    note = {"id": "N1", "severity": "P3", "claim": "a note", **{**BUG, "file": w.rel}}
    assert await answer(w, {"verdict": "approve", "findings": [note]}) == "started the reviewer, exchange 1"
    assert "findings[0].id 'N1' must be F followed by a number (F1, F2, …)" in await _brief_of_the_last(w)
    assert (
        await answer(w, {"verdict": "approve", "findings": [note | {"id": "F1"}]}) == "started the critic, exchange 1"
    )


async def _critic_after_a_failed_reviewer(w) -> dict:
    """G-0031: the reviewer fails once, then approves with three notes. The critic's answer to them, its extra verdict
    on the approval included."""
    cite = {**BUG, "file": w.rel}
    notes = [{"id": f"F{n}", "severity": "P3", "claim": f"note {n}", **cite} for n in (1, 2, 3)]
    assert await answer(w, {"verdict": "approve", "note": "x"}) == "started the reviewer, exchange 1"
    assert "not a valid reviewer envelope: it has a field that is not allowed" in (await turns(w))[0].block
    assert await answer(w, {"verdict": "approve", "findings": notes}) == "started the critic, exchange 1"
    doubt = {"verdict": "DISAGREE_EVIDENCE", "severity": "P2", "why": "a wrong result", "cite": cite}
    verdicts = [{"id": "F1", "verdict": "AGREE"}, {"id": "F2", **doubt}, {"id": "F3", "verdict": "AGREE"}]
    return {"verdicts": [*verdicts, {"id": "approval", **doubt}]}


async def test_a_critic_that_judges_too_much_is_run_again_though_the_reviewer_failed_once(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    extra = await _critic_after_a_failed_reviewer(w)
    only = "Judge exactly these: F1, F2, F3. Give no verdict with id approval."
    assert only in await _brief_of_the_last(w)
    assert await answer(w, extra) == "started the critic, exchange 1"
    assert [(t.role, t.attempt, t.state) for t in await turns(w)] == [
        ("reviewer", 1, "failed"),
        ("reviewer", 2, "done"),
        ("critic", 1, "failed"),
        ("critic", 2, "running"),
    ]
    again = await _brief_of_the_last(w)
    assert only in again and "was rejected: the critic must judge exactly F1, F2, F3." in again
    assert await answer(w, {"verdicts": extra["verdicts"][:-1]}) == "started the reviewer, exchange 2"


@pytest.mark.parametrize("role", ["critic", "reviewer"])
async def test_a_second_failure_by_the_same_role_holds_the_review(runner_env, tmp_path, role):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    extra = await _critic_after_a_failed_reviewer(w)
    if role == "critic":
        assert await answer(w, extra) == "started the critic, exchange 1"
    else:  # its second failure is in a later exchange
        assert await answer(w, {"verdicts": extra["verdicts"][:-1]}) == "started the reviewer, exchange 2"
    assert await answer(w, extra if role == "critic" else None) == "held: reviewer_unavailable"
    assert (await cycle_now(w)).hold_reason == "reviewer_unavailable"
    assert (await reviews(w))[-1].verdict["why"].startswith(f"the {role} failed twice in this review: ")


async def test_a_wrong_citation_is_malformed_not_a_finding(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    wrong = {"id": "F1", "severity": "P2", "claim": "x", "file": w.rel, "line": 1, "quote": "teapot,19.50"}
    await answer(w, {"verdict": "findings", "findings": [wrong]})
    [first, again] = await turns(w)
    assert first.state == "failed" and "quote" in first.block and again.attempt == 2


async def test_no_skill_holds_the_review_and_never_passes(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path, skill=False)
    assert "cannot run" in w.said and "Do not claim done" in w.said
    cycle = await cycle_now(w)
    assert (cycle.state, cycle.hold_reason) == ("held", "reviewer_unavailable")
    assert [r.state for r in await reviews(w)] == ["failed"]


async def test_an_explicit_model_taken_off_the_list_holds_never_substitutes(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    w.env.settings._goal_review_model = "claude-opus-5-5"
    [row] = await reviews(w)
    assert row.model == "claude-sonnet-5-5"  # pinned at the start: the review keeps its model
    w.env.settings._worker_models = ("claude-background",)  # its model is no longer allowed
    assert await answer(w, {"verdict": "approve"}) == "held: reviewer_unavailable"
    assert (await cycle_now(w)).hold_reason == "reviewer_unavailable"


async def test_an_explicit_review_model_is_used_and_checked_at_the_start(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    w.env.settings._worker_models = ("claude-background",)
    w.env.settings._goal_review_model = "claude-opus-5-5"
    await w.env.heart.store_procedure(
        ProcedureInput(name=review_runs.SKILL, description=SKILL_TEXT, core_patterns=["Cite"], tags=["skill"])
    )
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert not error and "cannot run" in said
    assert (await cycle_now(w)).hold_reason == "reviewer_unavailable"


async def test_new_work_during_the_review_makes_it_stale_not_a_failure(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Read more")
    assert not error, said
    [row] = await reviews(w)
    assert row.state == "stale"
    assert await step(w) is None  # the stale review is not stepped again
    assert await review_runs.sweep_late(w.db, w.env.settings, w.env.heart) == 1
    [late] = await turns(w)
    assert late.state == "late" and (await intention_of(w, r1.run_id)).state == "result_ready"  # the lead is told
    async with w.db.session() as s:
        assert (await s.get(Subtask, r1.run_id)).status == "cancelled"
    assert (await cycle_now(w)).state == "open"  # stale is never a failure


async def test_the_lead_cannot_use_the_reviews_members_or_its_tasks(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    for over in ({"member": "Reviewer"}, {"member": "critic"}):
        said, error = await assign(w, on=tools(w, arrival_n=5), **over)
        assert error and "none of" in said, said
    said, error = await assign(w, on=tools(w, arrival_n=6), type="reviewer", tools=None)
    assert error and "the review's own members" in said, said
    said, error = await assign(w, on=tools(w, arrival_n=7), persona=review_runs.SKILL)
    assert error and "the review's own role" in said, said
    [turn] = await turns(w)
    async with w.db.session() as s:
        n = (await s.get(TeamTask, turn.task_id)).n
    said, error = await assign(w, on=tools(w, arrival_n=8), member="Reader 3", continues=n)
    assert error and f"task {n} is a turn of the review" in said, said


async def test_a_review_run_is_never_routed_to_the_lead(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [turn] = await turns(w)
    store = w.env.heart.result_inbox
    await store.ensure_enabled_at()  # before the run ends: the inbox passes would select it
    async with w.db.session() as s:
        await s.execute(
            update(Subtask)
            .where(Subtask.id == turn.run_id)
            .values(status="completed", final_outcome="completed", result="RAW-REPORT", completed_at=func.now())
        )
        await s.commit()
        run = await s.get(Subtask, turn.run_id)
    assert await record_subtask_result(store, run, w.env.settings) is False
    for _tick in range(2):  # the worker's hook missed, then both of the reconciler's passes, twice
        assert await InboxSubtaskPass(w.db, store, w.env.settings).run(limit=1) == 0
        assert await repair_missing_results(w.db, store, w.env.settings, limit=1) == 0
    assert (await intention_of(w, turn.run_id)).state == "pending"
    async with w.db.session() as s:
        assert (await s.scalars(select(ResultInbox).where(ResultInbox.source_id == turn.run_id))).all() == []
    assert await step(w) == "started the reviewer, exchange 1"  # the review read it: no envelope, so a retry
    assert (await intention_of(w, turn.run_id)).state == "closed"
    async with w.db.session() as s:
        assert (await s.scalars(select(ResultInbox).where(ResultInbox.source_id == turn.run_id))).all() == []


async def test_a_review_run_reads_only_its_frozen_copies(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [turn] = await turns(w)
    out_file(w, 1, "prices.csv", "changed after the freeze\n")
    registered = {}

    class Dispatcher:
        def register(self, name, fn, schema):
            registered[name] = fn

    register_goal_file_tool(Dispatcher(), w.env.settings, w.db)
    read = registered["read_goal_file"]
    async with w.db.session() as s:
        task = await s.get(TeamTask, turn.task_id)
    stamp = team_task.TeamTask(task.id, task.root_id, task.n, task.token_cap)
    got = await read(path=w.rel, _task=stamp, _review=True)
    text = got["content"][0]["text"]
    assert "teapot,19.50" in text and "changed after" not in text and "2| teapot" in text
    listed = (await read(_task=stamp, _review=True))["content"][0]["text"]
    assert w.rel in listed and "INTENT" in listed and "may not cite" in listed
    # Any other path is read as a member reads it: a private builder's file is refused, its own folder's read.
    private = await read(path=out_file(w, 1, "notes.md", "a note\n"), _task=stamp, _review=True)
    assert private.get("is_error") and "reads private things" in private["content"][0]["text"]
    other = await read(path=out_file(w, task.n, "notes.md", "a note of its own\n"), _task=stamp, _review=True)
    assert not other.get("is_error") and other["content"][0]["text"].startswith("Context, cannot be cited: ")


async def test_each_role_run_passes_the_run_check_and_sees_only_its_inputs(runner_env, tmp_path):  # noqa: F811
    from nous.api.execution_context import ExecutionContext
    from nous.goals.team_work import task_loader

    w = await ready(runner_env, tmp_path)
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        await answer(w, {"verdict": "approve"})
        for turn, so_far in zip(await turns(w), (False, True), strict=True):
            async with w.db.session() as s:
                run = await s.get(Subtask, turn.run_id)
            context = ExecutionContext.for_subtask(run, "s")
            assert context.review and context.writes_no_memory
            block = await team_task.run_block(w.env.settings, run, context.team_task)
            assert block.startswith("### The work under review") and "shared" not in block
            assert "task_input" not in block  # the review so far is read in parts (read_goal_file), never one input
            assert (review_runs.SO_FAR in run.task) is so_far
            persona = await worker_options.worker_block(w.env.heart, w.env.settings, run)
            assert SKILL_TEXT in persona and "read_goal_file" in persona
    finally:
        team_task.set_task_loader(None)


async def test_switching_off_ends_the_review_without_a_pass(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    w.env.settings._goal_review_enabled = False
    assert await step(w) is None  # no new role run while off
    assert await review_runs.retire(w.db, w.env.settings) == 1
    [row] = await reviews(w)
    assert row.state == "invalid" and row.verdict["why"] == "switched off"
    assert await review_runs.sweep_late(w.db, w.env.settings, w.env.heart) == 1
    assert (await intention_of(w, r1.run_id)).state == "result_ready"
    w.env.settings._goal_review_enabled = True
    assert await review_runs.retire(w.db, w.env.settings) == 0
    for arrival in (2, 3):  # the same work again: a new candidate once, never the review that ended unjudged
        said, error = await tools(w, arrival_n=arrival).ready_for_review(summary=SUMMARY, outputs=[w.rel])
        assert not error and "Candidate 2" in said and "held" not in said, said
    first, second = await reviews(w)
    assert (first.state, second.generation, second.round) == ("invalid", 2, 1)  # no quality failure counted
    assert second.state in ("queued", "running") and (await cycle_now(w)).state == "open"


async def test_a_pinned_skill_that_is_no_longer_active_holds_the_next_turn(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    await w.env.heart.retire_procedure(row.skill_id)
    assert await answer(w, {"verdict": "approve"}) == "held: reviewer_unavailable"


async def test_the_lead_and_the_owner_see_the_review_members_but_not_their_findings(runner_env, tmp_path):  # noqa: F811
    from nous.goals.team_view import read_team

    w = await ready(runner_env, tmp_path)
    finding = {"id": "F1", "severity": "P1", "claim": "SECRET-CLAIM", **{**BUG, "file": w.rel}}
    await answer(w, {"verdict": "findings", "findings": [finding]})
    said, error = await tools(w, arrival_n=4).team_status()
    assert not error
    assert "(reviewer): done" in said and "(critic): queued" in said and "SECRET-CLAIM" not in said
    async with w.db.session() as s:
        shown = await read_team(s, w.agent, await s.get(Goal, w.goal.id), settings=w.env.settings)
    members = {t["member"]: t for t in shown["tasks"]}
    assert {"reviewer", "critic"} <= set(members) and members["critic"]["role"] == review_runs.SKILL


async def test_a_retry_is_told_why_its_last_try_was_rejected(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await answer(w, None)
    again = (await turns(w))[-1]
    async with w.db.session() as s:
        task = await s.get(TeamTask, again.task_id)
    assert "Your last try at this turn was rejected" in task.brief and "`review` field" in task.brief


async def test_a_retry_of_a_run_that_sent_no_report_is_told_to_send_it_with_the_tool(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    said = await answer(w, None, status="failed", outcome="incomplete_no_terminal")
    assert said == "started the reviewer, exchange 1"
    again = (await turns(w))[-1]
    async with w.db.session() as s:
        task = await s.get(TeamTask, again.task_id)
    assert (
        "Your last try at this turn was rejected: the run ended without calling submit_final_report: send your report "
        "with that tool. Correct that" in task.brief
    )


async def test_an_omission_cites_intent_and_long_files_are_read_in_parts(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    lines = review_runs.texts((await reviews(w))[0])[review_runs.INTENT_FILE]
    n = next(i for i, line in enumerate(lines, start=1) if line == w.goal.done_when.splitlines()[0])
    missing = {"id": "F1", "severity": "P1", "claim": "not done", "file": "INTENT", "line": n, "quote": lines[n - 1]}
    await answer(w, {"verdict": "findings", "findings": [missing]})
    assert [t.state for t in await turns(w)] == ["done", "running"]  # accepted: the critic is next

    long = [f"row {i} " + "x" * 80 for i in range(1, 501)]
    head, body, more = review_runs.page("big.csv", long, 0)
    assert head == "big.csv (500 lines)" and body.startswith("  1| row 1 ") and len(body) <= 20_000
    last = int(more.split('after "')[1].split('"')[0])
    _head, rest, _more = review_runs.page("big.csv", long, last)
    assert rest.splitlines()[0].startswith(f"{last + 1:>3}| row {last + 1} ")


async def test_a_binary_file_is_shown_by_what_it_is_and_never_holds_the_review(runner_env, tmp_path):  # noqa: F811
    from nous.goals.team_work import task_loader

    w = await world(runner_env, tmp_path)
    w.env.settings._worker_models = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-background")
    await w.env.heart.store_procedure(
        ProcedureInput(name=review_runs.SKILL, description=SKILL_TEXT, core_patterns=["Cite"], tags=["skill"])
    )
    said, error = await assign(w)
    assert not error, said
    csv = out_file(w, 1, "prices.csv", TEXT)
    png = out_file(w, 1, "chart.png", "x")
    with open(w.env.settings.workspace_dir + "/" + png, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n\xff\xfe")
    await finish_runs(w)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[csv, png])
    assert not error and "cannot run" not in said, said
    [r1] = await turns(w)
    async with w.db.session() as s:
        task = await s.get(TeamTask, r1.task_id)
    shown = "a binary file, image/png, 10 bytes, sha256 "
    assert f"chart.png\n  ({shown}" in task.brief and "\x89PNG" not in task.brief
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        name = next(line[2:] for line in task.brief.splitlines() if line.startswith("- ") and "chart.png" in line)
        role = await _context(w, r1.run_id)
        text, error = await _dispatcher(w).dispatch("read_goal_file", {"path": name}, context=role)
    finally:
        team_task.set_task_loader(None)
    assert not error and f"chart.png: {shown}" in text and "1|" not in text, text
    await answer(w, {"verdict": "approve"})
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) == "pass"
    assert (await cycle_now(w)).hold_reason is None


async def test_a_review_whose_step_keeps_failing_is_held_and_the_lead_told(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    [row] = await reviews(w)
    give_up = (w.db, w.env.settings, w.env.heart, w.store, w.goal.id, "it broke")
    assert await review_runs.give_up(*give_up, review_id=row.id, run_id=None) is None  # another state: not this one
    assert await review_runs.give_up(*give_up, review_id=row.id, run_id=r1.run_id) == "held: reviewer_unavailable"
    assert (await cycle_now(w)).hold_reason == "reviewer_unavailable"
    async with w.db.session() as s:  # the lead and the owner are told why
        [told] = (await s.scalars(select(ResultInbox).where(ResultInbox.correlation_id == str(row.id)))).all()
    assert told.body.endswith(f"\nWhy: it broke\n{review_runs.NOTHING_RAN}"), told.body
    view = await GoalReviewService(w.db, w.env.settings, w.store).view(w.agent, str(w.goal.id))
    assert review_field(view)["cycle"]["held_why"] == "it broke"
    assert (await intention_of(w, r1.run_id)).state == "result_ready"
    async with w.db.session() as s:
        assert (await s.get(Subtask, r1.run_id)).status == "cancelled"


async def test_an_allowed_explicit_review_model_runs_both_roles(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path, model="claude-opus-5-5")
    [row] = await reviews(w)
    assert (row.model, row.model_reason) == ("claude-opus-5-5", "the owner's review model")
    await answer(w, {"verdict": "approve"})
    async with w.db.session() as s:
        assert {(await s.get(Subtask, t.run_id)).model for t in await turns(w)} == {"claude-opus-5-5"}


# ---- the slice (b) review (Codex, 2026-12-16) --------------------------------------------------------------------


async def test_a_paused_goal_or_changed_work_is_never_held_by_a_failing_step(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    [r1] = await turns(w)
    give_up = (w.db, w.env.settings, w.env.heart, w.store, w.goal.id, "it broke")
    await w.store.pause(w.goal.id, actor="owner")
    assert await review_runs.give_up(*give_up, review_id=row.id, run_id=r1.run_id) is None
    await w.store.resume(w.goal.id, actor="owner")
    out_file(w, 1, "prices.csv", "kettle,1.00\n")
    said = await review_runs.give_up(*give_up, review_id=row.id, run_id=r1.run_id)
    assert said.startswith("stale: ") and (await cycle_now(w)).state == "open", said
    assert (await reviews(w))[0].state == "stale"


async def test_switched_off_while_the_last_agree_is_read_publishes_nothing(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    assert await answer(w, {"verdict": "approve"}) == "started the critic, exchange 1"
    original = review_runs.read_frozen

    def read(*args, **kwargs):
        w.env.settings._goal_review_enabled = False  # while the step plans, before it takes its locks
        return original(*args, **kwargs)

    monkeypatch.setattr(review_runs, "read_frozen", read)
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) is None
    [row] = await reviews(w)
    assert row.state == "running" and row.verdict is None


async def test_switched_off_at_a_roles_start_starts_nothing(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    from nous.goals.team_tools import TeamTools

    original = TeamTools._numbers

    async def numbers(*args, **kwargs):
        w.env.settings._goal_review_enabled = False  # while the role's start reads the budget; no run made yet
        return await original(*args, **kwargs)

    monkeypatch.setattr(TeamTools, "_numbers", numbers)
    assert await answer(w, {"verdict": "approve"}) is None
    assert [(t.role, t.state) for t in await turns(w)] == [("reviewer", "running")]  # nothing of the step kept


async def test_switched_off_in_the_budget_read_with_nothing_left_holds_nothing(runner_env, tmp_path, monkeypatch):  # noqa: F811
    import dataclasses

    from nous.goals.team_tools import TeamTools

    w = await ready(runner_env, tmp_path)
    original = TeamTools._numbers

    async def numbers(*args, **kwargs):
        got = await original(*args, **kwargs)
        w.env.settings._goal_review_enabled = False  # while the role's start reads the budget, which is spent
        return dataclasses.replace(got, left=0, goal_left=0)

    monkeypatch.setattr(TeamTools, "_numbers", numbers)
    assert await answer(w, {"verdict": "approve"}) is None
    assert [(t.role, t.state) for t in await turns(w)] == [("reviewer", "running")]
    [row] = await reviews(w)
    assert row.state == "running" and row.verdict is None
    assert (await cycle_now(w)).state == "open" and (await goal_now(w)).state == "active"


async def test_switched_off_while_a_hold_is_written_commits_nothing(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    [row] = await reviews(w)
    original = review_runs._outcome

    async def outcome(*args, **kwargs):
        got = await original(*args, **kwargs)
        w.env.settings._goal_review_enabled = False  # after the hold is written, before it commits
        return got

    monkeypatch.setattr(review_runs, "_outcome", outcome)
    give_up = (w.db, w.env.settings, w.env.heart, w.store, w.goal.id, "it broke")
    assert await review_runs.give_up(*give_up, review_id=row.id, run_id=r1.run_id) is None
    assert (await cycle_now(w)).state == "open" and (await goal_now(w)).state == "active"
    assert [(t.role, t.state) for t in await turns(w)] == [("reviewer", "running")]


async def test_a_finding_upheld_early_survives_the_run_cap(runner_env, tmp_path):  # noqa: F811
    """R1 raises F1 and F2; C1 upholds F1 and doubts F2, R and C argue F2 until the sixth role run: findings, with F1
    back to the lead as one quality failure, never an unresolved hold."""
    w = await ready(runner_env, tmp_path)
    cite = {**BUG, "file": w.rel}
    other = {"file": w.rel, "line": 1, "quote": "kettle,9.99"}
    findings = [
        {"id": "F1", "severity": "P1", "claim": "the teapot price is wrong", **cite},
        {"id": "F2", "severity": "P2", "claim": "the kettle price is stale", **other},
    ]
    doubt = {"verdicts": [{"id": "F2", "verdict": "DISAGREE_CONCERN", "why": "I am not sure"}]}
    keep = {"verdict": "findings", "responses": [{"id": "F2", "action": "maintain", "why": "it is", "cite": other}]}
    assert await answer(w, {"verdict": "findings", "findings": findings}) == "started the critic, exchange 1"
    agree_and_doubt = [{"id": "F1", "verdict": "AGREE"}, *doubt["verdicts"]]
    assert await answer(w, {"verdicts": agree_and_doubt}) == "started the reviewer, exchange 2"
    assert await answer(w, keep) == "started the critic, exchange 2"
    assert await answer(w, doubt) == "started the reviewer, exchange 3"
    assert await answer(w, None) == "started the reviewer, exchange 3"  # one error: the retry is the sixth run
    assert await answer(w, keep) == "findings"
    [row] = await reviews(w)
    assert row.state == "findings" and [f["id"] for f in row.verdict["upheld"]] == ["F1"]
    async with w.db.session() as s:
        [inbox] = (
            await s.scalars(select(ResultInbox).where(ResultInbox.source_id == (await turns(w))[-1].run_id))
        ).all()
    assert "F1" in inbox.body and "quality review 1 of 2" in inbox.body
    assert (await cycle_now(w)).state == "open"


async def test_a_lost_review_run_is_not_run_again_and_counts_as_the_retry(runner_env, tmp_path):  # noqa: F811
    from nous.goals.team_work import requeue_team_runs

    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    async with w.db.session() as s:
        await s.execute(update(Subtask).where(Subtask.id == r1.run_id).values(status="running"))
        await s.commit()
    assert await requeue_team_runs(w.db, w.agent, w.env.settings, w.env.heart, alive=(), at_start=True) == 1
    async with w.db.session() as s:
        assert (await s.get(Subtask, r1.run_id)).status == "failed"  # the same row is never queued again
    assert await step(w) == "started the reviewer, exchange 1"
    assert [(t.attempt, t.state) for t in await turns(w)] == [(1, "failed"), (2, "running")]
    assert await answer(w, None) == "held: reviewer_unavailable"  # malformed after the lost run: no third run
    assert len(await turns(w)) == 2


async def test_the_sixth_role_run_is_the_last(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    finding = {"id": "F1", "severity": "P1", "claim": "the teapot price is wrong", **{**BUG, "file": w.rel}}
    keep = [{"id": "F1", "action": "maintain", "why": "it is wrong", "cite": {**BUG, "file": w.rel}}]
    doubt = {"verdicts": [{"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "I am not sure"}]}
    assert await answer(w, {"verdict": "findings", "findings": [finding]}) == "started the critic, exchange 1"
    assert await answer(w, doubt) == "started the reviewer, exchange 2"
    assert await answer(w, {"verdict": "findings", "responses": keep}) == "started the critic, exchange 2"
    assert await answer(w, doubt) == "started the reviewer, exchange 3"
    assert await answer(w, None) == "started the reviewer, exchange 3"  # the retry: the sixth role run
    assert len(await turns(w)) == 6
    last = (await turns(w))[-1]
    async with w.db.session() as s:  # its failure was written, and the step that would start the next one crashed
        await s.execute(
            update(GoalReviewTurn)
            .where(GoalReviewTurn.run_id == last.run_id)
            .values(state="failed", block="the run ended failed")
        )
        await s.commit()
    assert await step(w) == "unresolved"  # no seventh run from the branch with nothing running
    assert len(await turns(w)) == 6 and (await cycle_now(w)).hold_reason == "unresolved"


async def test_a_copy_restored_after_the_plan_read_it_goes_stale_never_held(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    async with w.db.session() as s:
        [(_name, snapshot, _sha)] = await review_runs.frozen_items(s, row)
    copy = Path(w.env.settings.workspace_dir, *snapshot.split("/"))
    original, plan = copy.read_bytes(), review_runs.plan

    async def restored(*args, **kwargs):
        step = await plan(*args, **kwargs)
        copy.write_bytes(original)  # between the plan's read and the locked one
        return step

    copy.write_bytes(b"kettle,0.01\n")
    monkeypatch.setattr(review_runs, "plan", restored)
    said = await answer(w, {"verdict": "approve"}, read=False)  # a damaged copy is not read
    assert said.startswith("stale: ") and "changed" in said, said
    goal = await goal_now(w)
    assert (await reviews(w))[0].state == "stale" and (await cycle_now(w)).state == "open"
    assert (goal.state, goal.pause_reason, goal.pending_request) == ("active", None, None)


def _dispatcher(w):
    from nous.api.tools import ToolDispatcher

    dispatcher = ToolDispatcher()
    register_goal_file_tool(dispatcher, w.env.settings, w.db)
    return dispatcher


async def _context(w, run_id):
    from nous.api.execution_context import ExecutionContext

    async with w.db.session() as s:
        return ExecutionContext.for_subtask(await s.get(Subtask, run_id), "s")


async def test_the_dispatcher_routes_a_role_to_the_frozen_copies_and_any_other_run_to_the_live_files(
    runner_env,  # noqa: F811
    tmp_path,
):
    from nous.goals.team_work import task_loader

    w = await ready(runner_env, tmp_path)
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        out_file(w, 1, "prices.csv", "changed after the freeze\n")
        dispatcher = _dispatcher(w)
        [r1] = await turns(w)
        role = await _context(w, r1.run_id)
        assert role.review  # set from the run's own stamp, not by the caller
        text, error = await dispatcher.dispatch("read_goal_file", {"path": w.rel}, context=role)
        assert not error and "2| teapot,19.50" in text and "changed after" not in text
        text, error = await dispatcher.dispatch("read_goal_file", {"path": "INTENT"}, context=role)
        assert not error and w.goal.done_when.splitlines()[0] in text
        async with w.db.session() as s:
            builder = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.n == 1))
        ordinary = await _context(w, builder.run_id)
        assert not ordinary.review
        text, error = await dispatcher.dispatch("read_goal_file", {"path": w.rel}, context=ordinary)
        assert not error and "changed after the freeze" in text
        text, error = await dispatcher.dispatch("read_goal_file", {"path": "INTENT"}, context=ordinary)
        assert error  # the review's own texts are no file of an ordinary run
    finally:
        team_task.set_task_loader(None)


async def test_a_long_line_and_a_long_history_are_read_in_parts_within_the_workers_limits(
    runner_env,  # noqa: F811
    tmp_path,
):
    """A frozen line of 21,000 characters and a review so far of more than 100,000 (twenty findings, each answered),
    read whole through read_goal_file; no role's run is given an input over a worker's limit."""
    from nous.goals.team_work import task_loader

    w = await world(runner_env, tmp_path)
    w.env.settings._worker_models = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-background")
    await w.env.heart.store_procedure(
        ProcedureInput(name=review_runs.SKILL, description=SKILL_TEXT, core_patterns=["Cite"], tags=["skill"])
    )
    said, error = await assign(w)
    assert not error, said
    long_line = "".join(f"{i:05d}," for i in range(3500))  # 21,000 characters, no space
    rows = [f"row{i} " + " ".join(["word"] * 398) for i in range(1, 21)]  # 20 lines of 1,995 characters
    rel = out_file(w, 1, "prices.csv", "\n".join([long_line, *rows]) + "\n")
    await finish_runs(w)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert not error, said
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        dispatcher = _dispatcher(w)

        async def read_all(run_id, path: str) -> str:
            """Every part of ``path``, as the role is told to go on, the line numbers taken off."""
            role, after, got = await _context(w, run_id), "", []
            for _part in range(100):
                text, error = await dispatcher.dispatch("read_goal_file", {"path": path, "after": after}, context=role)
                assert not error, text
                got.append(text)
                if "read_goal_file with after" not in text:
                    return "".join(got)
                after = text.rsplit('after "', 1)[1].split('"', 1)[0]
            raise AssertionError("never ended")

        [r1] = await turns(w)
        first = await read_all(r1.run_id, rel)
        assert "Line 1 goes on" in first and long_line[-50:] in first and long_line[19_000:19_050] in first
        cite = {"file": rel, "line": 1, "quote": "03499,"}  # the end of the long line, read in its second part
        findings = [{"id": "F1", "severity": "P1", "claim": "x" * 2000, **cite}]
        findings += [
            {"id": f"F{n}", "severity": "P2", "claim": "y" * 2000, "file": rel, "line": n, "quote": rows[n - 2]}
            for n in range(2, 21)
        ]
        assert await answer(w, {"verdict": "findings", "findings": findings}) == "started the critic, exchange 1"
        against = {"file": rel, "line": 2, "quote": rows[0]}
        verdicts = [
            {"id": f"F{n}", "verdict": "DISAGREE_EVIDENCE", "why": "z" * 2000, "cite": against} for n in range(1, 21)
        ]
        assert await answer(w, {"verdicts": verdicts}) == "started the reviewer, exchange 2"
        r2 = (await turns(w))[-1]
        history = review_runs.so_far(await turns(w)).decode("utf-8")
        assert len(history) > team_task.INPUT_CHARS_MAX
        read = await read_all(r2.run_id, review_runs.SO_FAR)
        assert [line for line in history.splitlines() if line not in read] == []  # every line of it, in parts
        async with w.db.session() as s:
            run = await s.get(Subtask, r2.run_id)
        block = await team_task.run_block(w.env.settings, run, (await _context(w, r2.run_id)).team_task)
        assert "task_input" not in block  # the real reader of a run's inputs: nothing over its limit to read
    finally:
        team_task.set_task_loader(None)


async def test_the_team_log_shows_who_ran_the_review_and_at_what_cost_never_what_they_said(
    runner_env,  # noqa: F811
    tmp_path,
):
    w = await ready(runner_env, tmp_path)
    finding = {"id": "F1", "severity": "P1", "claim": "SECRET-CLAIM", **{**BUG, "file": w.rel}}
    await answer(w, {"verdict": "findings", "findings": [finding]})
    await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE", "why": "SECRET-WHY"}]})
    async with w.db.session() as s:
        await s.execute(
            update(Subtask)
            .where(Subtask.id.in_([t.run_id for t in await turns(w)]))
            .values(attempts=1, tokens_in=1200, tokens_out=34)
        )
        await s.commit()
    await team_log.copy_session(w.db, w.agent, w.env.settings, w.row.id)
    async with w.db.session() as s:
        lines = (await s.execute(select(TeamMessage).where(TeamMessage.session_id == w.row.id))).scalars().all()
    reports = [line for line in lines if line.kind == "report" and line.sender in review_runs.ROLES]
    assert sorted(line.sender for line in reports) == ["critic", "reviewer"]
    for line in reports:
        assert review_runs.SKILL in line.body and "claude-sonnet-5-5" in line.body and "1,234 tokens" in line.body
    leaked = [(line.kind, line.sender, line.source_key) for line in lines if "SECRET-" in line.body]
    assert leaked == []


async def test_a_role_run_whose_row_is_gone_is_a_lost_run(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    async with w.db.session() as s:  # the run's row is gone; its turn and its intention still name it
        await s.execute(delete(Subtask).where(Subtask.id == r1.run_id))
        await s.commit()
    assert await step(w) == "started the reviewer, exchange 1"
    first, again = await turns(w)
    assert (first.run_id, first.state, first.block, again.attempt) == (r1.run_id, "failed", "its run is gone", 2)
    assert (await intention_of(w, r1.run_id)).state == "closed"  # the lost run's intention does not stay open


async def test_past_the_roots_deadline_a_finished_critic_publishes_nothing(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    assert await answer(w, {"verdict": "approve"}) == "started the critic, exchange 1"
    async with w.db.session() as s:  # no expiry marker: only the deadline has passed
        past = func.now() - text("interval '1 minute'")
        await s.execute(update(Intention).where(Intention.id == w.root.id).values(deadline=past))
        await s.commit()
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) is None  # the direct step
    await w.driver.advance_reviews()
    assert len(await turns(w)) == 2 and (await reviews(w))[0].state == "running"
    await w.driver.close_finished()
    [row] = await reviews(w)
    cycle = await cycle_now(w)
    assert (row.state, row.verdict["outcome"], len(await turns(w))) == ("invalid", "invalid", 2)
    assert (cycle.state, cycle.hold_reason, (await goal_now(w)).state) == ("open", None, "active")


async def test_two_hundred_binary_files_keep_the_brief_within_its_limit(runner_env, tmp_path):  # noqa: F811
    from nous.goals.team_work import task_loader

    w = await world(runner_env, tmp_path)
    w.env.settings._worker_models = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-background")
    await w.env.heart.store_procedure(
        ProcedureInput(name=review_runs.SKILL, description=SKILL_TEXT, core_patterns=["Cite"], tags=["skill"])
    )
    said, error = await assign(w)
    assert not error, said
    csv = out_file(w, 1, "prices.csv", TEXT)
    for i in range(199):
        png = out_file(w, 1, f"charts/p{i:03}.png", "x")
        Path(w.env.settings.workspace_dir, *png.split("/")).write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
    await finish_runs(w)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[csv, png.rsplit("/", 1)[0] + "/"])
    assert not error and "cannot run" not in said, said
    [r1] = await turns(w)  # the task went in
    async with w.db.session() as s:
        brief = (await s.get(TeamTask, r1.task_id)).brief
    assert len(brief) <= 20_000 and w.goal.done_when.splitlines()[0] in brief  # INTENT still shown
    assert "You are R, the reviewer" in brief and "`review` field" in brief and "more files: list them" in brief
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        role = await _context(w, r1.run_id)
        listed, error = await _dispatcher(w).dispatch("read_goal_file", {}, context=role)
        assert not error and "charts/p198.png" in listed
        last, error = await _dispatcher(w).dispatch("read_goal_file", {"path": png}, context=role)
    finally:
        team_task.set_task_loader(None)
    assert not error and "p198.png: a binary file, image/png" in last, last


async def test_a_citation_to_a_made_up_file_never_names_it_in_the_hold(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    finding = {"id": "F1", "severity": "P1", "claim": "c", **{**BUG, "file": "ghp_MADE-UP-NAME.txt"}}
    await answer(w, {"verdict": "findings", "findings": [finding]})
    assert await answer(w, {"verdict": "findings", "findings": [finding]}) == "held: reviewer_unavailable"
    [row] = await reviews(w)
    assert "MADE-UP" not in row.verdict["why"] and "an invalid citation" in row.verdict["why"], row.verdict
    async with w.db.session() as s:
        told = [r.body for r in await s.scalars(select(ResultInbox).where(ResultInbox.correlation_id == str(row.id)))]
    assert told and not [b for b in told if "MADE-UP" in b], told


# ---- an approval counts only after every frozen file was read whole ------------------------------------------------

LONG = "\n".join(["x" * 25_000, *(f"row {i}," + "y" * 70 for i in range(1, 1001))]) + "\n"  # a long line, ~5 pages


async def read_pages(w, run_id, path: str, after: str = "", pages: int = 100, sent: bool = True) -> str:
    """Up to ``pages`` pages of ``path`` read by the role's run through the dispatcher, from ``after``, as it is told
    to go on, then (``sent``) carried by the run's next model request, as the runner counts them. The cursor the last
    page gave, "" at the end."""
    from nous.goals.team_work import task_loader

    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    shown: list[str] = []
    try:
        role, dispatcher = await _context(w, run_id), _dispatcher(w)
        for _ in range(pages):
            text, error = await dispatcher.dispatch("read_goal_file", {"path": path, "after": after}, context=role)
            assert not error, text
            shown.append(text)
            if "read_goal_file with after" not in text:
                after = ""
                break
            after = text.rsplit('after "', 1)[1].split('"', 1)[0]
        return after
    finally:
        team_task.set_task_loader(None)
        if sent:
            async with w.db.session() as s:
                await review_runs.credit(s, role.team_task.task_id, shown)
                await s.commit()


async def test_an_approval_after_one_page_goes_back_naming_the_rest_and_counts_once_all_is_read(
    runner_env,  # noqa: F811
    tmp_path,
):
    w = await ready(runner_env, tmp_path, text=LONG)
    [r1] = await turns(w)
    rest = await read_pages(w, r1.run_id, w.rel, pages=1)
    assert rest.startswith("0:")  # the first page ended inside the long line
    assert await answer(w, {"verdict": "approve"}, read=False) == "started the reviewer, exchange 1"
    first, again = await turns(w)
    assert first.state == "failed" and "Not yet seen" in first.block
    assert f'{w.rel} from after "{rest}" (lines 1-1001)' in first.block, first.block  # the rest of line 1, then all
    async with w.db.session() as s:
        brief = (await s.get(TeamTask, again.task_id)).brief
    assert "Your last try at this turn was rejected" in brief and w.rel in brief
    assert f'shown part of the frozen files; not yet: {w.rel} from after "{rest}"' in brief  # what it inherits

    assert await read_pages(w, again.run_id, w.rel, after=rest) == ""  # the retry reads on from there: both count
    assert await answer(w, {"verdict": "approve"}, read=False) == "started the critic, exchange 1"
    assert await read_pages(w, (await turns(w))[-1].run_id, w.rel) == ""
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}, read=False) == "pass"


async def test_a_critic_agreeing_with_an_approval_it_did_not_read_goes_back(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path, text=LONG)
    assert await answer(w, {"verdict": "approve"}) == "started the critic, exchange 1"
    agree = {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}
    assert await answer(w, agree, read=False) == "started the critic, exchange 1"  # what R read is not C's
    assert "agreed with the approval" in (await turns(w))[-2].block
    assert await read_pages(w, (await turns(w))[-1].run_id, w.rel) == ""
    assert await answer(w, agree, read=False) == "pass"


async def test_a_reader_that_jumps_with_after_is_still_refused(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path, text=LONG)
    [r1] = await turns(w)
    await read_pages(w, r1.run_id, w.rel, pages=2)  # the long line, and the first rows after it
    assert await read_pages(w, r1.run_id, w.rel, after="900") == ""  # then from line 901 to the end
    await answer(w, {"verdict": "approve"}, read=False)
    first = (await turns(w))[0]
    gap = first.block.split(f"{w.rel} from after ", 1)[1].split("(lines ", 1)[1]
    a, b = (int(x) for x in gap.split(")")[0].split("-"))
    assert 2 < a < 900 and b == 900, first.block  # the rows it jumped over, and only those


async def test_an_approval_never_read_holds_the_review_when_the_runs_are_used_up(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    approve = {"verdict": "approve"}
    assert await answer(w, approve, read=False) == "started the reviewer, exchange 1"
    assert await answer(w, None, read=False) == "started the reviewer, exchange 1"  # the one retry: still there
    for _ in range(review_runs.ROLE_RUNS_MAX - 3):
        assert await answer(w, approve, read=False) == "started the reviewer, exchange 1"
    assert [t.block.startswith(review_runs.UNREAD) for t in await turns(w) if t.state == "failed"] == [
        True,
        False,
        True,
        True,
        True,
    ]
    assert await answer(w, approve, read=False) == "held: reviewer_unavailable"  # the sixth run: no run left
    cycle = await cycle_now(w)
    assert (cycle.state, cycle.hold_reason) == ("held", "reviewer_unavailable")  # the review's means, not the work
    [row] = await reviews(w)
    assert "before every frozen file was read whole" in row.verdict["why"] and w.rel not in row.verdict["why"]


async def test_an_agree_never_read_at_the_last_role_run_holds_not_unresolved(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    finding = {"id": "F1", "severity": "P1", "claim": "the teapot price is wrong", **{**BUG, "file": w.rel}}
    keep = [{"id": "F1", "action": "maintain", "why": "it is wrong", "cite": {**BUG, "file": w.rel}}]
    drop = [{"id": "F1", "action": "withdraw", "why": "it is right", "cite": {**BUG, "file": w.rel}}]
    doubt = {"verdicts": [{"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "I am not sure"}]}
    assert await answer(w, {"verdict": "findings", "findings": [finding]}) == "started the critic, exchange 1"
    assert await answer(w, doubt, read=False) == "started the reviewer, exchange 2"  # a doubt needs no reading
    assert await answer(w, {"verdict": "findings", "responses": keep}) == "started the critic, exchange 2"
    assert await answer(w, doubt, read=False) == "started the reviewer, exchange 3"
    assert await answer(w, {"verdict": "approve", "responses": drop}) == "started the critic, exchange 3"
    agree = {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}
    assert await answer(w, agree, read=False) == "held: reviewer_unavailable"  # the sixth run: no retry left
    assert (await cycle_now(w)).hold_reason == "reviewer_unavailable"


async def test_a_team_file_read_by_its_path_is_still_no_citation(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    async with w.db.session() as s:
        n = (await s.get(TeamTask, r1.task_id)).n
    note = out_file(w, n, "notes.md", "kettle,9.99\nteapot,19.50\n")  # in the role's own folder
    assert await read_pages(w, r1.run_id, note) == ""  # readable: the fall-through to a member's reader
    finding = {"id": "F1", "severity": "P1", "claim": "the teapot price is wrong", **{**BUG, "file": note}}
    await answer(w, {"verdict": "findings", "findings": [finding]}, read=False)  # findings need no reading
    first, again = await turns(w)
    assert first.state == "failed" and "an invalid citation" in first.block and again.attempt == 2


def test_what_a_page_shows_is_counted_by_the_text_it_holds():
    lines = ["a" * 30_000, "short", ""]
    total = 30_000 + 1 + 6 + 1
    _head, _body, more, first = review_runs.page_span("f", lines, 0)
    assert first[0] == 0 and 19_000 < first[1] < 20_000 and more  # the first part of line 1, no number or hint
    _head, _body, end, rest = review_runs.page_span("f", lines, 0, first[1])
    assert rest == (first[1], total) and end == ""
    assert review_runs.owed({"f": lines}, {"f": [first]}) == {"f": [(first[1], total)]}
    assert review_runs.owed({"f": lines}, {"f": [first, rest]}) == {}
    assert review_runs.owed({"f": lines, "empty": []}, {"f": [(0, total - 1)]}) == {"f": [(total - 1, total)]}
    assert review_runs.merged([(5, 9), (0, 3), (3, 5), (12, 14)]) == [(0, 9), (12, 14)]
    words = review_runs.owed_words({"f": lines}, {"f": [(first[1], total)]})
    assert words == f'f from after "0:{first[1]}" (lines 1-3)'
    assert review_runs.place(lines, "") == (0, 0) and review_runs.place(lines, "1") == (1, 0)
    assert review_runs.place(lines, f"0:{first[1]}") == (0, first[1])
    for bad in ("3", "0:30001", "x", "-1", "1:", "1:x", "1.0"):  # past the end, or no place
        assert review_runs.place(lines, bad) is None, bad
    assert review_runs.place([], "") == (0, 0) and review_runs.place([], "1") is None
    cited = {review_runs.INTENT_FILE: ["Title: t"], review_runs.SUMMARY_FILE: ["done"]}
    assert set(review_runs.required({"f": lines}, cited)) == {"f", *cited}  # a brief's are counted as received
    assert review_runs.owed({"f": lines}, {"f": [(0, total + 1)]}) == {"f": [(0, total)]}  # past the end: no read
    assert review_runs.pages(lines) == 2 and review_runs.read_size([]) == "0 lines, 1 page of read_goal_file"


def _envelope(row, role: str, exchange: int, **body) -> str:
    return f"My review.\n{review_judge.MARKER}\n" + json.dumps(
        {"role": role, "exchange": exchange, "digest": row.digest, **body}
    )


async def _role_loop(
    w, turn, responses, settings_over: dict | None = None, collector: Any = None, **loop
) -> tuple[str, Any, Any]:
    """``turn``'s run through the real tool loop, the model answering ``responses`` (each a list of (id, tool, input),
    words, or an ApiResponse as it is) in turn, with read_goal_file and the report's check as a review run has them:
    what the loop said, the report collector, and the API mock."""
    import functools
    from unittest.mock import AsyncMock, MagicMock

    from nous.api.anthropic_client import ApiResponse
    from nous.api.runner import AgentRunner, Conversation, Message
    from nous.api.subtask_tools import SUBMIT_FINAL_REPORT_SCHEMA, SubtaskReportCollector
    from nous.api.subtask_tools import make_submit_final_report_executor as executor_of
    from nous.config import Settings
    from nous.goals.team_work import task_loader

    role, files = await _context(w, turn.run_id), _dispatcher(w)
    settings = Settings(
        _env_file=None,
        **{
            "agent_id": w.env.settings.agent_id,
            "model": "claude-haiku-4-5-20251001",
            "background_model": "claude-haiku-4-5-20251001",
            "thinking_mode": "off",
            "max_turns": 4,
            "compaction_enabled": False,
            "action_gating_enabled": False,
            "claim_verification_enabled": False,
            "execution_ledger_enabled": False,
            "anti_hallucination_prompt": False,
            "api_background_streaming_enabled": False,
            "cache_split_system_prompt": False,
            **(settings_over or {}),
        },
    )
    runner = AgentRunner(cognitive=MagicMock(), brain=MagicMock(), heart=MagicMock(db=w.db), settings=settings)
    runner._dispatcher = MagicMock()
    runner._dispatcher.available_tools = MagicMock(return_value=files.tool_definitions())

    async def dispatch(name, args, **_):
        return await files.dispatch(name, args, context=role)

    runner._dispatcher.dispatch = dispatch

    def response(calls) -> ApiResponse:
        if isinstance(calls, str):  # a response of words only
            usage = {"input_tokens": 10, "output_tokens": 5}
            return ApiResponse(content=[{"type": "text", "text": calls}], stop_reason="end_turn", usage=usage)
        blocks = [{"type": "tool_use", "id": f"t{n}", "name": name, "input": args} for n, name, args in calls]
        return ApiResponse(content=blocks, stop_reason="tool_use", usage={"input_tokens": 10, "output_tokens": 5})

    runner._api = AsyncMock()
    runner._api.call = AsyncMock(  # an exception in ``responses``: that request fails
        side_effect=[calls if isinstance(calls, Exception | ApiResponse) else response(calls) for calls in responses]
    )
    collector = SubtaskReportCollector() if collector is None else collector
    check = functools.partial(review_runs.report_problem, w.db, w.env.settings, turn.task_id)
    conversation = Conversation(session_id="s")
    conversation.messages.append(Message(role="user", content="review"))
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    team_task.set_review_hooks(review_runs.hooks(w.db, w.env.settings))
    try:
        said, *_ = await runner._tool_loop(
            system_prompt="sys",
            conversation=conversation,
            frame_id="task",
            is_subtask=True,
            extra_tools={"submit_final_report": (SUBMIT_FINAL_REPORT_SCHEMA, executor_of(collector, check))},
            context=role,
            **{"max_tool_calls": 10, **loop},
        )
    finally:
        team_task.set_task_loader(None)
        team_task.set_review_hooks(None)
    return said, collector, runner._api.call


async def test_a_last_page_read_and_an_approval_in_one_response_do_not_count(runner_env, tmp_path):  # noqa: F811
    """The runner runs every call of a response before the model sees a result: the page is counted only once a later
    request carried it, so the approval in the same response is refused and the next one is taken."""
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    [r1] = await turns(w)
    approve = {"summary": _envelope(row, "reviewer", 1, verdict="approve")}
    said, collector, call = await _role_loop(
        w,
        r1,
        [
            [(1, "read_goal_file", {"path": w.rel}), (2, "submit_final_report", approve)],
            [(3, "submit_final_report", approve)],
        ],
    )
    assert said == "Report submitted." and call.await_count == 2
    sent = call.await_args_list[1].args[0]["messages"][-1]["content"]
    refused = next(b for b in sent if isinstance(b, dict) and b.get("tool_use_id") == "t2")
    assert refused["is_error"] and "Not yet seen" in str(refused["content"]), refused
    assert collector.get() == approve  # the approval of the next response, after the page was sent
    async with w.db.session() as s:
        coverage = (await s.scalar(select(GoalReviewTurn).where(GoalReviewTurn.task_id == r1.task_id))).coverage
    assert coverage[review_runs.REFUSED] is True and coverage["staged"] == [] and coverage["read"][w.rel]


async def test_a_review_run_that_ends_with_words_is_told_once_and_still_cannot_approve_unread_work(
    runner_env,  # noqa: F811
    tmp_path,
):
    """A role's run that ends its turn with words (G-26) is told once to send its report with the tool; its approval of
    work it has not read is still refused, it reads, and its next approval is taken. Every request's usage counts."""
    from nous.api.runner import TEXT_END_NOTE

    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    [r1] = await turns(w)
    approve = {"summary": _envelope(row, "reviewer", 1, verdict="approve")}
    usage = {"input_tokens": 0, "output_tokens": 0, "tool_calls": 0}
    responses = [
        "I approve the work.",
        [(1, "submit_final_report", approve)],
        [(2, "read_goal_file", {"path": w.rel})],
        [(3, "submit_final_report", approve)],
    ]
    said, collector, call = await _role_loop(w, r1, responses, token_cap=10**9, usage_out=usage)
    assert said == "Report submitted." and call.await_count == 4 and collector.get() == approve
    sent = [c.args[0]["messages"] for c in call.await_args_list]
    said_then, told = sent[1][-2:]  # the API's form: the last user message carries a cache mark
    assert said_then["role"] == "assistant" and "I approve the work." in str(said_then["content"])
    assert told["role"] == "user" and TEXT_END_NOTE in str(told["content"])
    assert sum(TEXT_END_NOTE in str(m["content"]) for m in sent[3]) == 1  # told once
    refused = next(b for b in sent[2][-1]["content"] if isinstance(b, dict) and b.get("tool_use_id") == "t1")
    assert refused["is_error"] and "Not yet seen" in str(refused["content"]), refused  # the reading gate holds
    assert (usage["input_tokens"], usage["output_tokens"]) == (4 * 10, 4 * 5)


async def test_a_review_runs_report_as_json_still_cannot_approve_unread_work(runner_env, tmp_path):  # noqa: F811
    """A role's run that ends with words twice is asked for its report as JSON (no tool can run, the effort kept beside
    the format); that report goes through the report's own check, so an approval of work not read is refused, and the
    run ends without a report as before. Every request's usage counts."""
    from nous.api.runner import REPORT_AS_JSON_NOTE

    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    [r1] = await turns(w)
    approve = {"summary": _envelope(row, "reviewer", 1, verdict="approve")}
    usage = {"input_tokens": 0, "output_tokens": 0, "tool_calls": 0}
    sonnet = {"model": "claude-sonnet-5-5", "background_model": "claude-sonnet-5-5", "effort": "medium"}
    said, collector, call = await _role_loop(
        w,
        r1,
        ["The work is fine.", "I approve it.", json.dumps(approve)],
        settings_over=sonnet,
        token_cap=10**9,
        usage_out=usage,
    )
    assert said == json.dumps(approve) and call.await_count == 3 and collector.get() is None
    payloads = [c.args[0] for c in call.await_args_list]
    assert [p.get("tool_choice") for p in payloads] == [None, None, {"type": "none"}]
    assert [p["output_config"].get("format") is not None for p in payloads] == [False, False, True]
    assert {p["output_config"]["effort"] for p in payloads} == {"medium"}  # the format is added, the effort kept
    assert [t["name"] for t in payloads[2]["tools"]] == [t["name"] for t in payloads[0]["tools"]]
    assert REPORT_AS_JSON_NOTE in str(payloads[2]["messages"][-1]["content"])
    async with w.db.session() as s:
        coverage = (await s.scalar(select(GoalReviewTurn).where(GoalReviewTurn.task_id == r1.task_id))).coverage
    assert coverage[review_runs.REFUSED] is True  # the reading gate refused it
    assert (usage["input_tokens"], usage["output_tokens"]) == (3 * 10, 3 * 5)
    await answer(w, None, status="failed", outcome="incomplete_no_terminal", read=False)
    async with w.db.session() as s:
        brief = (await s.get(TeamTask, (await turns(w))[-1].task_id)).brief
    assert review_runs.UNREAD in brief and "without calling submit_final_report" not in brief  # it did send one


def _reply(blocks: list[dict], stop: str = "end_turn") -> Any:
    from nous.api.anthropic_client import ApiResponse

    return ApiResponse(content=blocks, stop_reason=stop, usage={"input_tokens": 10, "output_tokens": 5})


def _fresh_usage() -> dict[str, int]:
    return {"input_tokens": 0, "output_tokens": 0, "tool_calls": 0}


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
async def test_a_reply_that_did_not_end_of_itself_is_neither_nudged_nor_made_a_report(runner_env, tmp_path, stop):  # noqa: F811
    """A refusal (billed, HTTP 200) or a reply cut off at max_tokens leaves the recovery: at the first text end no
    nudge, at the JSON round no report from its words, even when they parse. No further request; usage once each."""
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    [r1] = await turns(w)
    report = json.dumps({"summary": _envelope(row, "reviewer", 1, verdict="findings", findings=[])})
    for responses, requests in (
        ([_reply([{"type": "text", "text": "I will not review this."}], stop)], 1),
        (["The work is fine.", "I approve it.", _reply([{"type": "text", "text": report}], stop)], 3),
    ):
        usage = _fresh_usage()
        said, collector, call = await _role_loop(w, r1, responses, token_cap=10**9, usage_out=usage)
        assert call.await_count == requests and collector.get() is None and said != "Report submitted."
        assert usage == {"input_tokens": 10 * requests, "output_tokens": 5 * requests, "tool_calls": 0}


async def test_a_rejected_report_as_json_at_the_call_limit_ends_the_review_run_as_a_refused_call_would(
    runner_env,  # noqa: F811
    tmp_path,
):
    """With its one tool call taken by an approval as JSON refused unread, the run ends with ReviewRunEnded, as a real
    refused report at the limit does: no closing request, nothing sent after it."""
    from nous.api.subtask_tools import SubtaskReportCollector

    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    [r1] = await turns(w)
    approve = {"summary": _envelope(row, "reviewer", 1, verdict="approve")}
    usage, collector = _fresh_usage(), SubtaskReportCollector()
    with pytest.raises(team_task.ReviewRunEnded, match="the run reached its 1 tool calls"):
        await _role_loop(
            w,
            r1,
            ["The work is fine.", "I approve it.", json.dumps(approve)],
            collector=collector,
            max_tool_calls=1,
            token_cap=10**9,
            usage_out=usage,
        )
    assert usage == {"input_tokens": 3 * 10, "output_tokens": 3 * 5, "tool_calls": 1} and collector.get() is None


async def test_a_nudged_review_run_reads_the_last_page_and_its_approval_as_json_is_taken(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """The nudge leads it to read; the page counts once a request carried it, so its approval as JSON after more words
    is taken. The thinking of each reply (signed, redacted) goes back unchanged and in order, beside its words."""
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    [r1] = await turns(w)
    approve = {"summary": _envelope(row, "reviewer", 1, verdict="approve")}
    first = [
        {"type": "thinking", "thinking": "", "signature": "sig-1"},
        {"type": "redacted_thinking", "data": "opaque-1"},
        {"type": "text", "text": "I approve the work."},
    ]
    second = [
        {"type": "thinking", "thinking": "", "signature": "sig-2"},
        {"type": "redacted_thinking", "data": "opaque-2"},
        {"type": "text", "text": "Read it all; I approve."},
    ]
    sonnet = {"model": "claude-sonnet-5-5", "thinking_mode": "adaptive", "effort": "medium"}
    seen: list[dict] = []  # what the coverage counted as read, after each response's credit
    from nous.api.runner import AgentRunner

    real = AgentRunner._review_credit

    async def credit(self, ctx, messages):
        await real(self, ctx, messages)
        async with w.db.session() as s:
            cover = (await s.scalar(select(GoalReviewTurn).where(GoalReviewTurn.task_id == r1.task_id))).coverage
        seen.append(dict(cover.get("read", {})))

    monkeypatch.setattr(AgentRunner, "_review_credit", credit)
    last = [{"type": "thinking", "thinking": "", "signature": "sig-3"}, {"type": "text", "text": json.dumps(approve)}]
    said, collector, call = await _role_loop(
        w,
        r1,
        [_reply(first), [(1, "read_goal_file", {"path": w.rel})], _reply(second), _reply(last)],
        settings_over=sonnet,
        token_cap=10**9,
    )
    assert said == "Report submitted." and collector.get() == approve and call.await_count == 4
    payloads = [c.args[0] for c in call.await_args_list]
    assert all(p["thinking"] == {"type": "adaptive"} for p in payloads)
    assert [m["content"] for m in payloads[1]["messages"] if m["role"] == "assistant"][-1] == first
    assert [m["content"] for m in payloads[3]["messages"] if m["role"] == "assistant"][-1] == second
    assert payloads[3]["tool_choice"] == {"type": "none"} and payloads[3]["output_config"]["effort"] == "medium"
    assert payloads[3]["output_config"]["format"]["type"] == "json_schema"
    assert w.rel not in seen[1] and w.rel in seen[2]  # the page counts once the next request carried it


# Real source, about four pages: SmartCompress cuts a page of it to about a quarter (pruning and compaction would cut
# more), so only the review's bypass lets its pages reach the model whole.
SOURCE = (Path(review_runs.__file__).read_text(encoding="utf-8") * 2)[:75_000]


async def test_a_long_source_file_read_page_by_page_is_counted_whole_with_compression_on(runner_env, tmp_path):  # noqa: F811
    """With SmartCompress, pruning and compaction at their defaults, a review run's pages reach the model whole (the
    review's bypass), so each counts, and the approval after the last of them is taken."""
    w = await ready(runner_env, tmp_path, text=SOURCE)
    [row] = await reviews(w)
    [r1] = await turns(w)
    lines, cursors, at = SOURCE.splitlines(), [""], (0, 0)
    while True:
        _head, _body, more, _span = review_runs.page_span(w.rel, lines, *at)
        if not more:
            break
        cursors.append(more.rsplit('after "', 1)[1].split('"', 1)[0])
        at = review_runs.place(lines, cursors[-1])
    assert len(cursors) >= 3
    approve = {"summary": _envelope(row, "reviewer", 1, verdict="approve")}
    reads = [[(n, "read_goal_file", {"path": w.rel, "after": c})] for n, c in enumerate(cursors)]
    said, collector, call = await _role_loop(
        w,
        r1,
        [*reads, [(99, "submit_final_report", approve)]],
        settings_over={"max_turns": 20, "compaction_enabled": True, "tool_pruning_enabled": True},
    )
    assert collector.get() == approve, said
    async with w.db.session() as s:
        coverage = (await s.scalar(select(GoalReviewTurn).where(GoalReviewTurn.task_id == r1.task_id))).coverage
    assert coverage["read"][w.rel] == [[0, review_runs.ends_of(lines)[-1]]] and coverage["staged"] == []


async def test_a_review_run_at_its_call_limit_ends_with_no_closing_call(runner_env, tmp_path):  # noqa: F811
    """At its call limit a review role's run makes no closing call (a role not done reading is not forced to report):
    it ends for a fresh run, and the last round's page, never sent, does not count."""
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    with pytest.raises(team_task.ReviewRunEnded, match="1 tool calls"):
        await _role_loop(w, r1, [[(1, "read_goal_file", {"path": w.rel})]], max_tool_calls=1, token_cap=10**9)
    async with w.db.session() as s:
        coverage = (await s.scalar(select(GoalReviewTurn).where(GoalReviewTurn.task_id == r1.task_id))).coverage
    assert w.rel not in coverage["read"] and [e["file"] for e in coverage["staged"]] == [w.rel]
    assert review_runs.INTENT_FILE in coverage["read"]  # its brief: carried by the one request that went out


async def test_a_review_run_gets_the_report_check_only_with_the_hooks_bound(runner_env, tmp_path):  # noqa: F811
    from nous.handlers.subtask_executor import _report_check

    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    role = await _context(w, r1.run_id)
    assert _report_check(role) is None  # goals off: no hooks
    team_task.set_review_hooks(review_runs.hooks(w.db, w.env.settings))
    try:
        assert _report_check(role) is not None
        async with w.db.session() as s:
            builder = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.n == 1))
        assert _report_check(await _context(w, builder.run_id)) is None  # not a review run
    finally:
        team_task.set_review_hooks(None)


async def test_a_report_refused_unread_at_the_last_role_run_holds_not_unresolved(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    finding = {"id": "F1", "severity": "P1", "claim": "the teapot price is wrong", **{**BUG, "file": w.rel}}
    keep = [{"id": "F1", "action": "maintain", "why": "it is wrong", "cite": {**BUG, "file": w.rel}}]
    doubt = {"verdicts": [{"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "I am not sure"}]}
    assert await answer(w, {"verdict": "findings", "findings": [finding]}) == "started the critic, exchange 1"
    assert await answer(w, doubt, read=False) == "started the reviewer, exchange 2"
    assert await answer(w, {"verdict": "findings", "responses": keep}) == "started the critic, exchange 2"
    assert await answer(w, doubt, read=False) == "started the reviewer, exchange 3"
    drop = [{"id": "F1", "action": "withdraw", "why": "it is right", "cite": {**BUG, "file": w.rel}}]
    assert await answer(w, {"verdict": "approve", "responses": drop}) == "started the critic, exchange 3"
    [row] = await reviews(w)
    last = (await turns(w))[-1]
    agree = {"summary": _envelope(row, "critic", 3, verdicts=[{"id": "approval", "verdict": "AGREE"}])}
    problem = await review_runs.report_problem(w.db, w.env.settings, last.task_id, agree)
    assert problem and "agreed with the approval" in problem and w.rel in problem
    disagree = {
        "summary": _envelope(row, "critic", 3, verdicts=[{"id": "approval", "verdict": "DISAGREE_CONCERN", "why": "?"}])
    }
    assert await review_runs.report_problem(w.db, w.env.settings, last.task_id, disagree) is None  # needs no reading
    # the run ends without a report (its closing call was refused too): the sixth run, so a hold, never unresolved
    assert await answer(w, None, status="failed", outcome="errored", read=False) == "held: reviewer_unavailable"
    assert (await cycle_now(w)).hold_reason == "reviewer_unavailable"


async def test_a_review_role_reads_only_its_frozen_files_and_team_task_files(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    from nous.goals.team_work import task_loader

    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        role, dispatcher = await _context(w, r1.run_id), _dispatcher(w)

        async def read(path: str, after: str = "") -> tuple[str, bool]:
            return await dispatcher.dispatch("read_goal_file", {"path": path, "after": after}, context=role)

        text, error = await read("")
        assert not error and w.rel in text and "INTENT" in text and "may not cite" in text
        absolute = str(Path(w.env.settings.workspace_dir, w.rel))
        for alias in (f"./{w.rel}", w.rel.upper(), w.rel.replace("/", "\\"), absolute):  # the live file, respelled
            text, error = await read(alias)
            assert error and "not one of the files" in text, (alias, text)
        text, error = await read(w.rel, "99")
        assert error and "no place" in text
        Path(w.env.settings.workspace_dir, "notes").mkdir(exist_ok=True)
        Path(w.env.settings.workspace_dir, "notes", "plan.md").write_text("the owner's notes\n")
        text, error = await read("notes/plan.md")  # outside every task's folder: never the owner's live files
        assert error and "frozen files" in text, text
        async with w.db.session() as s:
            n = (await s.get(TeamTask, r1.task_id)).n
        text, error = await read(out_file(w, n, "notes.md", "mine\n"))
        assert not error and text.startswith("Context, cannot be cited: ") and "mine" in text
        other = f"intentions/{uuid.uuid4()}/tasks/1/out/notes.md"  # a task of another goal's session
        Path(w.env.settings.workspace_dir, *other.split("/")).parent.mkdir(parents=True)
        Path(w.env.settings.workspace_dir, *other.split("/")).write_text("not this goal's\n")
        text, error = await read(other)
        assert error and "reads private things or stays offline" in text, text
        shared = f"intentions/{role.team_task.root_id}/tasks/shared/out/notes.md"  # the online members' folder
        Path(w.env.settings.workspace_dir, *shared.split("/")).parent.mkdir(parents=True)
        Path(w.env.settings.workspace_dir, *shared.split("/")).write_text("shared\n")
        text, error = await read(shared)
        assert error, text  # only while the owner lets online members share it
        monkeypatch.setattr(w.env.settings, "_team_online_shared_mode", "on")
        text, error = await read(shared)
        assert not error and text.startswith("Context, cannot be cited: ") and "shared" in text
        async with w.db.session() as s:  # a run its review no longer knows: nothing is read
            await s.execute(delete(GoalReviewTurn).where(GoalReviewTurn.task_id == r1.task_id))
            await s.commit()
        text, error = await read(w.rel)
        assert error and "bound to no review" in text
    finally:
        team_task.set_task_loader(None)


async def test_a_review_frozen_before_the_reading_check_keeps_its_reader(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    async with w.db.session() as s:
        await s.execute(
            text("UPDATE brain.goal_reviews SET request = request - 'reader' WHERE id = :id"), {"id": row.id}
        )
        await s.commit()
    [r1] = await turns(w)
    assert await read_pages(w, r1.run_id, w.rel) == ""
    async with w.db.session() as s:
        turn = await s.scalar(select(GoalReviewTurn).where(GoalReviewTurn.task_id == r1.task_id))
    coverage = turn.coverage or {}  # its brief was staged when it started, under the reader that checks
    assert w.rel not in coverage.get("read", {}) and all(e["file"] != w.rel for e in coverage.get("staged", []))
    assert await answer(w, {"verdict": "approve"}, read=False) == "started the critic, exchange 1"  # no check
    c1 = (await turns(w))[-1]
    text_, error = await _dispatcher(w).dispatch(
        "read_goal_file", {"path": "notes.md"}, context=await _context(w, c1.run_id)
    )
    assert error and "not one of the files" in text_
    async with w.db.session() as s:
        said = (await s.get(TeamTask, c1.task_id)).brief
        meta = (await s.get(Subtask, c1.run_id)).metadata_
    assert "Audit R's claims, not the code in isolation" in said and "Only the frozen files" not in said  # as told then
    block = team_task.review_block([], checked=meta[team_task.REVIEW_CHECKED_KEY])
    assert "Nothing else can be read" in block and "cannot be cited" not in block


@pytest.mark.parametrize("stamp", ["none", False, True])
async def test_a_review_run_queued_before_the_stamp_is_told_the_old_reader(runner_env, tmp_path, stamp):  # noqa: F811
    from nous.api.execution_context import ExecutionContext
    from nous.goals.team_work import task_loader

    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    async with w.db.session() as s:
        run = await s.get(Subtask, r1.run_id)
        meta = dict(run.metadata_)
        meta.pop(team_task.REVIEW_CHECKED_KEY)  # queued by the code before the stamp
        if stamp != "none":
            meta[team_task.REVIEW_CHECKED_KEY] = stamp
        run.metadata_ = meta
        await s.commit()
        run = await s.get(Subtask, r1.run_id)
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        block = await team_task.run_block(w.env.settings, run, ExecutionContext.for_subtask(run, "s").team_task)
    finally:
        team_task.set_task_loader(None)
    assert ("Nothing else can be read" in block) is (stamp is not True)
    assert ("An approval counts only once" in block) is (stamp is True)


@pytest.mark.parametrize("value", [5, "2", True, None])
async def test_a_review_frozen_under_an_unknown_reader_reads_nothing_and_holds(runner_env, tmp_path, value):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    async with w.db.session() as s:
        await s.execute(
            text(
                "UPDATE brain.goal_reviews SET request = request || jsonb_build_object('reader', CAST(:v AS jsonb)) "
                "WHERE id = :id"
            ),
            {"id": row.id, "v": json.dumps(value)},
        )
        await s.commit()
    [r1] = await turns(w)
    text_, error = await _dispatcher(w).dispatch(
        "read_goal_file", {"path": w.rel}, context=await _context(w, r1.run_id)
    )
    assert error and "cannot be read now" in text_
    assert await answer(w, {"verdict": "approve"}) == "held: reviewer_unavailable"
    assert "a reader this harness does not know" in (await reviews(w))[-1].verdict["why"]


async def _brief_of(w, turn) -> str:
    async with w.db.session() as s:
        return (await s.get(TeamTask, turn.task_id)).brief


async def _done(w, turn, body: dict) -> None:
    """``turn`` accepted with ``body`` as its envelope, as a step before a crash wrote it: the next step replays it."""
    [row] = (await reviews(w))[-1:]
    parsed = review_judge.parse(
        _envelope(row, turn.role, turn.exchange, **body), role=turn.role, exchange=turn.exchange, digest=str(row.digest)
    )
    async with w.db.session() as s:
        await s.execute(
            update(GoalReviewTurn)
            .where(GoalReviewTurn.task_id == turn.task_id)
            .values(state="done", envelope=parsed.model_dump(mode="json"))
        )
        await s.commit()


@pytest.mark.parametrize("first", ["its request failed", "lost before it was sent", "its brief was delivered"])
@pytest.mark.parametrize("path", ["live", "replay"])
async def test_intent_and_summary_shown_in_a_brief_count_only_once_a_request_delivered_it(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    first,
    path,
):
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    assert review_runs.LONG.format(review_runs.INTENT_FILE) not in await _brief_of(w, r1)  # shown whole
    delivered = first == "its brief was delivered"
    if delivered:  # its first request succeeded, its run then failed
        async with w.db.session() as s:
            await review_runs.credit(s, r1.task_id, [])
            await s.commit()
    monkeypatch.setattr(review_runs, "BRIEF_CHARS", 100)  # the retry's reason makes its brief too long to show them
    if first == "lost before it was sent":
        async with w.db.session() as s:
            await s.execute(delete(Subtask).where(Subtask.id == r1.run_id))
            await s.commit()
        assert await step(w) == "started the reviewer, exchange 1"
    else:
        assert (
            await answer(w, None, status="failed", outcome="errored", read=False) == "started the reviewer, exchange 1"
        )
    _first, r2 = await turns(w)
    assert review_runs.LONG.format(review_runs.INTENT_FILE) in await _brief_of(w, r2)  # only named: read as a file
    assert await read_pages(w, r2.run_id, w.rel) == ""  # the work only, never INTENT or SUMMARY
    agree = {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}
    if path == "replay":  # both accepted before a crash: the next step replays them
        await _done(w, r2, {"verdict": "approve"})
        assert await step(w) == "started the critic, exchange 1"
        c1 = (await turns(w))[-1]
        await read_whole(w, c1)
        await _done(w, c1, agree)
        if delivered:
            assert await step(w) == "pass"
        else:
            assert await step(w) == "started the reviewer, exchange 2"
            assert await answer(w, {"verdict": "approve"}, read=False) == "started the reviewer, exchange 2"
            assert await answer(w, {"verdict": "approve"}) == "pass"
        return
    if not delivered:
        assert await answer(w, {"verdict": "approve"}, read=False) == "started the reviewer, exchange 1"
        refused = (await turns(w))[1]
        assert refused.block.startswith(review_runs.UNREAD) and review_runs.INTENT_FILE in refused.block
        r3 = (await turns(w))[-1]
        for name in (review_runs.INTENT_FILE, review_runs.SUMMARY_FILE):
            assert await read_pages(w, r3.run_id, name) == ""
    assert await answer(w, {"verdict": "approve"}, read=False) == "started the critic, exchange 1"
    assert await answer(w, agree) == "pass"


@pytest.mark.parametrize("path", ["live", "replay"])
async def test_role_runs_used_up_by_approvals_sent_back_unread_hold_never_unresolved(runner_env, tmp_path, path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    for _ in range(review_runs.ROLE_RUNS_MAX - 1):
        assert await answer(w, {"verdict": "approve"}, read=False) == "started the reviewer, exchange 1"
    assert all(t.block.startswith(review_runs.UNREAD) for t in await turns(w) if t.state == "failed")
    if path == "live":  # the sixth run reads it all and approves: the critic has no run left
        assert await answer(w, {"verdict": "approve"}) == "held: reviewer_unavailable"
    else:
        last = (await turns(w))[-1]
        await read_whole(w, last)
        await _done(w, last, {"verdict": "approve"})
        assert await step(w) == "held: reviewer_unavailable"
    assert (await cycle_now(w)).hold_reason == "reviewer_unavailable"
    assert "role runs were used up reading the work" in (await reviews(w))[-1].verdict["why"]


async def test_reading_bound_to_another_candidate_counts_nothing(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    await read_whole(w, r1)
    async with w.db.session() as s:
        turn = await s.scalar(select(GoalReviewTurn).where(GoalReviewTurn.task_id == r1.task_id))
        turn.coverage = {**turn.coverage, "digest": "0" * 64}
        await s.commit()
    assert await answer(w, {"verdict": "approve"}, read=False) == "started the reviewer, exchange 1"
    assert "Not yet seen" in (await turns(w))[0].block


def test_a_run_makes_progress_only_with_text_no_other_run_of_its_role_was_sent():
    from types import SimpleNamespace

    row = SimpleNamespace(agent_id="a", id="r", digest="d" * 64)
    bound = {"f": "h"}

    def turn(run: str, role: str, *spans) -> SimpleNamespace:
        t = SimpleNamespace(role=role, run_id=run, state="done")
        t.coverage = {
            **review_runs.binding(row, role, run, bound),
            "staged": [],
            "read": {"f": [list(p) for p in spans]},
        }
        return t

    first, critic = turn("1", "reviewer", (0, 100)), turn("2", "critic", (100, 200))
    assert not review_runs.newly_credited(row, [first, critic, (now := turn("3", "reviewer", (20, 100)))], now, bound)
    assert review_runs.newly_credited(row, [first, critic, (now := turn("3", "reviewer", (90, 101)))], now, bound)
    assert not review_runs.newly_credited(row, [first, (now := turn("3", "reviewer"))], now, bound)  # nothing sent
    now = turn("3", "reviewer", (150, 160))
    now.coverage["digest"] = "e" * 64  # bound to another candidate: counts nothing
    assert not review_runs.newly_credited(row, [first, now], now, bound)


async def test_runs_that_read_on_use_no_role_run_and_end_at_the_reading_ceiling(runner_env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(review_runs, "READING_RUNS_MAX", review_runs.ROLE_RUNS_MAX + 1)
    w = await ready(runner_env, tmp_path, text="a" * 200_000 + "\n")  # about ten pages
    after = ""
    for _ in range(review_runs.READING_RUNS_MAX):  # each reads one page more, then approves: sent back, read on
        after = await read_pages(w, (await turns(w))[-1].run_id, w.rel, after=after, pages=1)
        assert after
        assert await answer(w, {"verdict": "approve"}, read=False) == "started the reviewer, exchange 1"
    assert len(await turns(w)) > review_runs.ROLE_RUNS_MAX  # none of them was a role run
    await read_pages(w, (await turns(w))[-1].run_id, w.rel, after=after, pages=1)
    assert await answer(w, {"verdict": "approve"}, read=False) == "held: reviewer_unavailable"  # past the ceiling
    assert f"in {review_runs.READING_RUNS_MAX} runs that read on" in (await reviews(w))[-1].verdict["why"]


async def test_a_failed_model_request_leaves_its_pages_staged_and_uncounted(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [r1] = await turns(w)
    with pytest.raises(Exception, match="the model is down"):
        await _role_loop(w, r1, [[(1, "read_goal_file", {"path": w.rel})], RuntimeError("the model is down")])
    async with w.db.session() as s:
        coverage = (await s.scalar(select(GoalReviewTurn).where(GoalReviewTurn.task_id == r1.task_id))).coverage
    assert [e["file"] for e in coverage["staged"]] == [w.rel] and w.rel not in coverage["read"]
    assert review_runs.INTENT_FILE in coverage["read"]  # its brief: the first request succeeded


def test_a_late_runs_reading_counts_nothing():
    from types import SimpleNamespace

    row = SimpleNamespace(agent_id="a", id="r", digest="d" * 64)
    bound = {"f": "h"}

    def turn(run: str, state: str) -> SimpleNamespace:
        coverage = {**review_runs.binding(row, "reviewer", run, bound), "staged": [], "read": {"f": [[0, 5]]}}
        return SimpleNamespace(role="reviewer", run_id=run, state=state, coverage=coverage)

    assert review_runs.credited(row, [turn("1", "late")], "reviewer", bound) == {}
    assert review_runs.credited(row, [turn("1", "late"), turn("2", "done")], "reviewer", bound) == {"f": [(0, 5)]}


@pytest.mark.parametrize(
    ("severity", "verdict", "outcome"),
    [
        ("P3", "findings", "pass"),
        ("P3", "approve", "pass"),
        ("P2", "findings", "findings"),
    ],
)
async def test_review_severity_and_lead_notes(runner_env, tmp_path, severity, verdict, outcome):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    item = {"id": "F1", "severity": severity, "claim": "Check the price label", **{**BUG, "file": w.rel}}
    assert await answer(w, {"verdict": verdict, "findings": [item]}) == "started the critic, exchange 1"
    assert await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}) == outcome
    [row] = await reviews(w)
    assert row.state == outcome and row.verdict["upheld"][0]["severity"] == severity
    last = (await turns(w))[-1]
    async with w.db.session() as s:
        inbox = await s.scalar(select(ResultInbox).where(ResultInbox.source_id == last.run_id))
    assert "Check the price label" in inbox.body
    if severity == "P3":
        assert "Notes" in inbox.body and "done_claim" in inbox.body and "quality review" not in inbox.body
    else:
        assert "quality review 1 of 2" in inbox.body


def test_review_severity_words_and_cap():
    for words in review_runs._V3_WORDS.values():  # READER 3, as it was
        assert "a wrong result" in words and "an implied edge case with no test" in words and "everything else" in words
    for words in review_runs._ROLE_WORDS.values():  # one text of what blocks, in every role's words
        assert review_runs.SEVERITY in words and "an implied edge case" not in words
    assert "OUT_OF_SCOPE never applies to a P1 in delivered code" in review_runs._ROLE_WORDS["critic", True]
    note = review_judge.Finding(id="F1", severity="P3", claim="typo", **{**BUG, "file": "notes.txt"})
    state = review_judge.State(findings={"F1": note}, upheld=["F1"])
    assert review_runs._cap(state).kind == "pass"
    state.forced.append("F1")
    assert review_runs._cap(state).kind == "findings"
    assert review_judge.decide(state, [("critic", 1)]).kind == "findings"


async def test_p3_agreement_still_requires_reading_the_work(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    note = {**BUG, "file": w.rel, "id": "F1", "severity": "P3", "claim": "Typo"}
    await answer(w, {"verdict": "approve", "findings": [note]})
    agree = {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}
    assert await answer(w, agree, read=False) == "started the critic, exchange 1"
    assert await answer(w, agree) == "pass"


@pytest.mark.parametrize("verdict", ["approve", "findings"])
async def test_retained_note_lets_critic_finish_reading(runner_env, tmp_path, verdict):  # noqa: F811
    w = await ready(runner_env, tmp_path, text=TEXT + "pot,3.00\n")
    cite = {**BUG, "file": w.rel}
    issues = [
        {**cite, "id": "F1", "severity": "P2", "claim": "Wrong price"},
        {"file": w.rel, "line": 1, "quote": "kettle,9.99", "id": "F2", "severity": "P3", "claim": "Typo"},
    ]
    assert await answer(w, {"verdict": "findings", "findings": issues}) == "started the critic, exchange 1"
    await received(w, (await turns(w))[-1], {w.rel: [[0, len(TEXT)]]})
    verdicts = [
        {"id": "F1", "verdict": "DISAGREE_EVIDENCE", "why": "Price matches", "cite": cite},
        {"id": "F2", "verdict": "AGREE"},
    ]
    assert await answer(w, {"verdicts": verdicts}, read=False) == "started the reviewer, exchange 2"
    withdraw = {"id": "F1", "action": "withdraw", "why": "Agreed"}
    assert await answer(w, {"verdict": verdict, "responses": [withdraw]}) == "started the critic, exchange 2"
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) == "pass"
    [row] = await reviews(w)
    assert [item["id"] for item in row.verdict["upheld"]] == ["F2"]


@pytest.mark.parametrize("report", ["approve", "new_blocker", "empty"])
async def test_reviewer_reads_on_after_critic_drops_last_blocker(runner_env, tmp_path, report):  # noqa: F811
    w = await ready(runner_env, tmp_path, text=TEXT + "pot,3.00\n")
    issues = [
        {**BUG, "file": w.rel, "id": "F1", "severity": "P2", "claim": "Wrong price"},
        {"file": w.rel, "line": 1, "quote": "kettle,9.99", "id": "F2", "severity": "P3", "claim": "Typo"},
    ]
    await received(w, (await turns(w))[0], {w.rel: [[0, len(TEXT)]]})
    assert await answer(w, {"verdict": "findings", "findings": issues}, read=False) == "started the critic, exchange 1"
    intent = review_runs.texts((await reviews(w))[0])["INTENT"]
    verdicts = [
        {
            "id": "F1",
            "verdict": "OUT_OF_SCOPE",
            "why": "Not required",
            "cite": {"file": "INTENT", "line": 1, "quote": intent[0]},
        },
        {"id": "F2", "verdict": "AGREE"},
    ]
    assert await answer(w, {"verdicts": verdicts}) == "started the reviewer, exchange 2"
    if report == "new_blocker":
        new = {"file": w.rel, "line": 3, "quote": "pot,3.00", "id": "F3", "severity": "P1", "claim": "Wrong total"}
        assert await answer(w, {"verdict": "findings", "findings": [new]}) == "started the critic, exchange 2"
        assert await answer(w, {"verdicts": [{"id": "F3", "verdict": "AGREE"}]}) == "findings"
        [review] = await reviews(w)
        assert [f["id"] for f in review.verdict["upheld"]] == ["F2", "F3"]
        return
    if report == "empty":
        assert await answer(w, {"verdict": "findings"}) == "started the reviewer, exchange 2"
        assert "findings" in (await turns(w))[-2].block
    assert await answer(w, {"verdict": "approve"}) == "pass"


async def test_reader_two_keeps_old_words_and_old_judge(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    async with w.db.session() as s:
        await s.execute(update(type(row)).where(type(row).id == row.id).values(request={**row.request, "reader": 2}))
        await s.commit()
    note = {**BUG, "file": w.rel, "id": "F1", "severity": "P3", "claim": "Typo"}
    assert await answer(w, {"verdict": "findings", "findings": [note]}) == "started the critic, exchange 1"
    critic = (await turns(w))[-1]
    async with w.db.session() as s:
        brief = (await s.get(TeamTask, critic.task_id)).brief
    assert "Severity — what blocks" not in brief
    assert await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}) == "findings"


async def test_passed_cycle_shows_notes_separately(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    note = {**BUG, "file": w.rel, "id": "F1", "severity": "P3", "claim": "Typo"}
    await answer(w, {"verdict": "approve", "findings": [note]})
    assert await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}) == "pass"
    cycle = (await GoalReviewService(w.db, w.env.settings, w.store).view(w.agent, str(w.goal.id)))["cycle"]
    assert cycle["findings"] == [] and "Typo" in cycle["notes"][0]


async def test_disputed_p3_reaches_lead_at_exchange_cap(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    cite = {**BUG, "file": w.rel}
    note = {**cite, "id": "F1", "severity": "P3", "claim": "Check the spelling"}
    await answer(w, {"verdict": "approve", "findings": [note]})
    doubt = {"verdicts": [{"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "Spelling looks right"}]}
    for exchange in (2, 3):
        assert await answer(w, doubt) == f"started the reviewer, exchange {exchange}"
        keep = {"id": "F1", "action": "maintain", "why": "Typo", "cite": cite}
        said = await answer(w, {"verdict": "approve", "responses": [keep]})
        assert said == f"started the critic, exchange {exchange}"
    assert await answer(w, doubt) == "pass"
    [row] = await reviews(w)
    assert not row.verdict["upheld"] and not row.verdict["unresolved"]
    assert row.verdict["notes"][0]["id"] == "F1"
    last = (await turns(w))[-1]
    async with w.db.session() as s:
        inbox = await s.scalar(select(ResultInbox).where(ResultInbox.source_id == last.run_id))
    assert "Notes" in inbox.body and "Check the spelling" in inbox.body and "done_claim" in inbox.body


async def test_replayed_pass_lets_critic_complete_missing_reading(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await answer(w, {"verdict": "approve"})
    agree = {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}
    await _done(w, (await turns(w))[-1], agree)
    assert await step(w) == "started the critic, exchange 2"
    assert await answer(w, agree) == "pass"


@pytest.mark.parametrize("reader", [1, 2, 3])
async def test_all_out_of_scope_still_audits_approval(runner_env, tmp_path, reader):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    async with w.db.session() as s:
        request = {**row.request, "reader": reader}
        await s.execute(update(type(row)).where(type(row).id == row.id).values(request=request))
        await s.commit()
    item = {**BUG, "file": w.rel, "id": "F1", "severity": "P2", "claim": "Unrequested change"}
    await answer(w, {"verdict": "findings", "findings": [item]})
    cite = {"file": "INTENT", "line": 1, "quote": review_runs.texts(row)["INTENT"][0]}
    drop = {"id": "F1", "verdict": "OUT_OF_SCOPE", "why": "Not required", "cite": cite}
    assert await answer(w, {"verdicts": [drop]}) == "started the reviewer, exchange 2"
    assert await answer(w, {"verdict": "approve"}) == "started the critic, exchange 2"
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) == "pass"


async def test_disputed_severity_at_cap_holds_for_owner(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    cite = {**BUG, "file": w.rel}
    await answer(w, {"verdict": "approve"})
    doubt = {"id": "approval", "verdict": "DISAGREE_CONCERN", "why": "Check the price"}
    await answer(w, {"verdicts": [doubt]})
    keep = {"id": "approval", "action": "maintain", "why": "Correct", "cite": cite}
    await answer(w, {"verdict": "approve", "responses": [keep]})
    await answer(w, {"verdicts": [doubt]})
    note = {**cite, "id": "F1", "severity": "P3", "claim": "Incorrect total"}
    withdraw = {"id": "approval", "action": "withdraw", "why": "Price is wrong"}
    r3 = {"verdict": "findings", "responses": [withdraw], "findings": [note]}
    assert await answer(w, r3) == "started the critic, exchange 3"
    challenge = {"id": "F1", "verdict": "DISAGREE_CONCERN", "severity": "P1", "why": "Wrong result"}
    assert await answer(w, {"verdicts": [challenge]}) == "unresolved"
    [row] = await reviews(w)
    assert row.verdict["unresolved"] == [note] and not row.verdict["notes"]
    assert (await cycle_now(w)).hold_reason == "unresolved"


def test_what_blocks_under_reader_four():
    """G-0031: a missing test blocked as P2 while a silently incomplete result was filed as a note."""
    rules = review_runs.SEVERITY
    blocking, note = rules.split("P3, a note that never blocks")
    assert "silently incomplete or mislabelled" in blocking and "a crash on valid input" in blocking
    assert "impractical at a size the task states or clearly implies" in blocking
    assert "A missing test, or a test that cannot fail, is P3 by itself" in note
    assert "unless INTENT explicitly requires that test as a deliverable" in note
    assert "that wrong result is the finding" in note
    critic = review_runs._ROLE_WORDS["critic", True]
    assert "naming the concrete input and the wrong outcome it gives" in critic
    assert "naming the concrete input" not in review_runs._V3_WORDS["critic", True]
    assert review_runs.READER == 4 and review_runs.NOTES_READER == 3


@pytest.mark.parametrize(
    "severity, claim, outcome",
    [
        ("P3", "No test for an empty grid", "pass"),  # a missing test alone: a note
        ("P1", "On a grid that starts at x=0 only odd states are returned, numbered 0 and 1", "findings"),
    ],
)
async def test_a_missing_test_alone_is_a_note_and_the_wrong_result_it_hides_blocks(
    runner_env,  # noqa: F811
    tmp_path,
    severity,
    claim,
    outcome,
):
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    assert row.request["reader"] == review_runs.READER
    finding = {**BUG, "file": w.rel, "id": "F1", "severity": severity, "claim": claim}
    verdict = "approve" if severity == "P3" else "findings"
    assert await answer(w, {"verdict": verdict, "findings": [finding]}) == "started the critic, exchange 1"
    async with w.db.session() as s:
        brief = (await s.get(TeamTask, (await turns(w))[-1].task_id)).brief
    assert review_runs.SEVERITY in brief and review_runs.NOTHING_RUN in brief
    assert await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}) == outcome
    [row] = await reviews(w)
    assert row.state == outcome
    said, journal = await outcome_told(w, row)
    assert said.endswith(f"\n{review_runs.NOTHING_RAN}") and journal.endswith(review_runs.NOTHING_RAN)


async def outcome_told(w, row) -> tuple[str, str]:
    """The outcome of review ``row`` as the lead is told it, and the journal line the owner reads."""
    async with w.db.session() as s:
        [body] = await s.scalars(select(ResultInbox.body).where(ResultInbox.correlation_id == str(row.id)))
        journal = await s.scalar(
            select(GoalJournal.text).where(GoalJournal.goal_id == w.goal.id).order_by(GoalJournal.seq.desc()).limit(1)
        )
    return body, journal


async def test_reader_three_keeps_its_severity_words_and_its_notes(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    async with w.db.session() as s:
        await s.execute(update(type(row)).where(type(row).id == row.id).values(request={**row.request, "reader": 3}))
        await s.commit()
    note = {**BUG, "file": w.rel, "id": "F1", "severity": "P3", "claim": "Typo"}
    assert await answer(w, {"verdict": "approve", "findings": [note]}) == "started the critic, exchange 1"
    async with w.db.session() as s:
        brief = (await s.get(TeamTask, (await turns(w))[-1].task_id)).brief
    assert "an implied edge case with no test" in brief and review_runs.SEVERITY not in brief
    assert review_runs.NOTHING_RUN not in brief  # reader 3's words are as they were
    assert await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}) == "pass"
    said, journal = await outcome_told(w, (await reviews(w))[-1])
    assert "Nothing was run" not in said and "Nothing was run" not in journal
