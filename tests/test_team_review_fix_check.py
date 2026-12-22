"""The review after one with findings checks the fixes (G-0031): the earlier blocking findings carried in as E1, E2, …,
the changed files read again and the unchanged ones not, by the reviewer and the critic both."""

from __future__ import annotations

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from test_goal_teams_assign import assign, tools, world
from test_team_review_ready import SUMMARY, finish_runs, out_file, reviews
from test_team_review_runs import BUG, SKILL_TEXT, TEXT, answer, received, turns

from nous import team_task
from nous.goals import review_runs
from nous.heart.schemas import ProcedureInput
from nous.storage.models import Goal, GoalReview, ResultInbox, Subtask, TeamTask

pytestmark = pytest.mark.postgres_only

NOTES = "# Prices\nIn dollars.\n"
FIXED = "kettle,9.99\nteapot,18.50\n"
P1 = {"id": "F1", "severity": "P1", "claim": "the teapot price is wrong"}


async def ready_two(runner_env, tmp_path):  # noqa: F811
    """A team goal whose task made prices.csv and notes.md, declared ready, and its first review with one upheld P1
    on prices.csv: the reviewer and the critic each read every file whole."""
    w = await ready_one(runner_env, tmp_path)
    assert await answer(w, {"verdict": "findings", "findings": [{**P1, **BUG, "file": w.rel}]}) == (
        "started the critic, exchange 1"
    )
    assert await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}) == "findings"
    return w


async def ready_one(runner_env, tmp_path):  # noqa: F811
    """As ``ready_two``, up to its first review's reviewer run."""
    w = await world(runner_env, tmp_path)
    w.env.settings._worker_models = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-background")
    w.env.settings._goal_review_model = "auto"
    await w.env.heart.store_procedure(
        ProcedureInput(name=review_runs.SKILL, description=SKILL_TEXT, core_patterns=["Cite"], tags=["skill"])
    )
    said, error = await assign(w)
    assert not error, said
    w.rel, w.notes = out_file(w, 1, "prices.csv", TEXT), out_file(w, 1, "notes.md", NOTES)
    await finish_runs(w)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[w.rel, w.notes])
    assert not error and "a check of the fixes" not in said, said
    return w


async def fix(w, *, prices: str | None = FIXED, arrival: int = 3) -> str:
    """A fix task given out and finished, prices.csv rewritten (``prices``), and the work declared ready again."""
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Fix the teapot", continues=1)
    assert not error, said
    if prices is not None:
        out_file(w, 1, "prices.csv", prices)
    async with w.db.session() as s:
        task = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.member == "Reader 2"))
        await s.execute(
            update(Subtask).where(Subtask.id == task.run_id).values(status="completed", final_outcome="completed")
        )
        await s.commit()
    said, error = await tools(w, arrival_n=arrival).ready_for_review(summary=SUMMARY, outputs=[w.rel, w.notes])
    assert not error, said
    return said


async def told(w, row) -> str:
    """The outcome of review ``row`` as the lead is told it."""
    async with w.db.session() as s:
        [body] = await s.scalars(select(ResultInbox.body).where(ResultInbox.correlation_id == str(row.id)))
    return body


async def running(w):
    return next(t for t in await turns(w) if t.state == "running")


async def brief_of(w, turn) -> str:
    async with w.db.session() as s:
        return (await s.get(TeamTask, turn.task_id)).brief


FIXED_CITE = {"file": "", "line": 2, "quote": "teapot,18.50"}


def fixed_e1(w) -> dict:
    return {"id": "E1", "action": "withdraw", "why": "The price is right now", "cite": {**FIXED_CITE, "file": w.rel}}


async def test_a_fix_check_reads_only_the_changed_file_and_the_critic_audits_the_fix(runner_env, tmp_path):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    said = await fix(w)
    assert "a check of the fixes to candidate 1" in said, said
    first, row = await reviews(w)
    carried = row.request["fix_check"]
    assert carried["of"] == str(first.id) and carried["generation"] == 1
    assert [(f["id"], f["was"], f["severity"]) for f in carried["findings"]] == [("E1", "F1", "P1")]
    r1 = await running(w)
    brief = await brief_of(w, r1)
    assert "## FIX CHECK" in brief and "E1 (P1)" in brief and f"Changed or new since then: {w.rel}" in brief
    assert "1 of them your role read whole then" in brief  # notes.md, read whole in review 1
    assert f"not yet: {w.rel}" in brief and w.notes not in brief.split("not yet:")[1].split("\n")[0]
    async with w.db.session() as s:
        schema = (await s.get(Subtask, r1.run_id)).metadata_[team_task.REVIEW_SCHEMA_KEY]
    assert schema["properties"]["responses"]["items"]["properties"]["id"] == {"type": "string", "enum": ["E1"]}

    await received(w, r1, {w.rel: [[0, len(FIXED)]]})  # only the changed file, in this review
    said = await answer(w, {"verdict": "approve", "responses": [fixed_e1(w)]}, read=False)
    assert said == "started the critic, exchange 1"  # never a pass on the reviewer alone: a fix it claims is audited
    c1 = await running(w)
    assert "## FIX CHECK" in (critic := await brief_of(w, c1)) and "Judge exactly these: E1, approval" in critic
    await received(w, c1, {w.rel: [[0, len(FIXED)]]})
    agree = [{"id": fid, "verdict": "AGREE"} for fid in ("E1", "approval")]
    assert await answer(w, {"verdicts": agree}, read=False) == "pass"
    [_, row] = await reviews(w)
    assert row.verdict["dropped"] == ["E1"]


async def test_an_approval_that_skipped_the_changed_file_goes_back_unread(runner_env, tmp_path):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    await fix(w)
    r1 = await running(w)
    await received(w, r1, {w.notes: [[0, len(NOTES)]]})  # the unchanged file again, not the changed one
    assert await answer(w, {"verdict": "approve", "responses": [fixed_e1(w)]}, read=False) == (
        "started the reviewer, exchange 1"
    )
    refused = next(t for t in await turns(w) if t.run_id == r1.run_id)
    assert refused.state == "failed" and refused.block.startswith(review_runs.UNREAD) and w.rel in refused.block
    assert w.notes not in refused.block


async def test_a_disputed_fix_goes_back_to_the_reviewer_for_three_exchanges(runner_env, tmp_path):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    await fix(w)
    assert await answer(w, {"verdict": "approve", "responses": [fixed_e1(w)]}) == "started the critic, exchange 1"
    doubt = {"id": "E1", "verdict": "DISAGREE_CONCERN", "why": "E1 still there"}
    first = {"verdicts": [doubt, {"id": "approval", "verdict": "AGREE"}]}
    for exchange in (2, 3):
        assert await answer(w, first if exchange == 2 else {"verdicts": [doubt]}) == (
            f"started the reviewer, exchange {exchange}"
        )
        assert (
            await answer(w, {"verdict": "approve", "responses": [fixed_e1(w)]})
            == f"started the critic, exchange {exchange}"
        )
    assert await answer(w, {"verdicts": [doubt]}) == "unresolved"
    [_, row] = await reviews(w)
    assert [(t.role, t.exchange) for t in await turns(w) if t.review_id == row.id] == [
        ("reviewer", 1),
        ("critic", 1),
        ("reviewer", 2),
        ("critic", 2),
        ("reviewer", 3),
        ("critic", 3),
    ]
    assert [f["id"] for f in row.verdict["unresolved"]] == ["E1"] and "E1" not in row.verdict["dropped"]


async def test_a_fix_claimed_beside_a_new_finding_is_audited_and_a_dispute_is_carried(runner_env, tmp_path):  # noqa: F811
    """R withdrew E1 as fixed and raised a new P1: C judges both, and the fix C disputes to the cap is neither dropped
    nor silent: the outcome names it, and it is what a next fix check carries."""
    w = await ready_two(runner_env, tmp_path)
    await fix(w)
    new = {"id": "F1", "severity": "P1", "claim": "the kettle price is wrong", **KETTLE, "file": w.rel}
    body = {"verdict": "findings", "findings": [new], "responses": [fixed_e1(w)]}
    assert await answer(w, body) == "started the critic, exchange 1"
    assert "Judge exactly these: E1, F1" in await brief_of(w, await running(w))
    doubt = {"id": "E1", "verdict": "DISAGREE_CONCERN", "why": "E1 still there"}
    assert (
        await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}, doubt]}) == "started the reviewer, exchange 2"
    )
    assert "withdraw it again only with a citation" in await brief_of(w, await running(w))
    for exchange in (2, 3):
        assert await answer(w, {"verdict": "findings", "responses": [fixed_e1(w)]}) == (
            f"started the critic, exchange {exchange}"
        )
        nxt = "findings" if exchange == 3 else f"started the reviewer, exchange {exchange + 1}"
        assert await answer(w, {"verdicts": [doubt]}) == nxt
    [_, row] = await reviews(w)
    assert [f["id"] for f in row.verdict["upheld"]] == ["F1"] and "E1" not in row.verdict["dropped"]
    assert [(f["id"], f["severity"]) for f in row.verdict["unresolved"]] == [("E1", "P1")]
    assert [(f["id"], f["severity"]) for f in review_runs.still_open(row.verdict)] == [("F1", "P1"), ("E1", "P1")]
    said = await told(w, row)
    assert "Still disputed when the review ended" in said and "the critic disputes" in said


async def test_an_earlier_finding_still_there_blocks_and_holds_after_two_failures(runner_env, tmp_path):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    await fix(w, prices=None)  # prices.csv unchanged: the fix did not land
    still = {"id": "E1", "action": "maintain", "why": "Unchanged", "cite": {**BUG, "file": w.rel}}
    assert await answer(w, {"verdict": "findings", "responses": [still]}) == "started the critic, exchange 1"
    assert await answer(w, {"verdicts": [{"id": "E1", "verdict": "AGREE"}]}) == "findings"
    async with w.db.session() as s:
        goal = await s.get(Goal, w.goal.id)
    assert goal.pause_reason == "waiting_for_owner"  # the hold after two failed reviews: no third review


@pytest.mark.parametrize(
    "severity, where, outcome",
    [
        ("P1", "notes", "findings"),  # a serious defect blocks wherever it is
        ("P2", "notes", "pass"),  # a new P2 in an unchanged file is a note
        ("P2", "prices", "findings"),  # in a changed file it blocks
    ],
)
async def test_what_a_new_finding_blocks_in_a_fix_check(runner_env, tmp_path, severity, where, outcome):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    await fix(w)
    cite = (
        {"file": w.notes, "line": 2, "quote": "In dollars."}
        if where == "notes"
        else {"file": w.rel, "line": 1, "quote": "kettle,9.99"}
    )
    new = {"id": "F1", "severity": severity, "claim": "a defect", **cite}
    verdict = "findings" if outcome == "findings" else "approve"
    body = {"verdict": verdict, "findings": [new], "responses": [fixed_e1(w)]}
    assert await answer(w, body) == "started the critic, exchange 1"
    judged = ["E1", "F1"]  # the fix is audited by its id; an approve with a finding audits no approval
    assert await answer(w, {"verdicts": [{"id": fid, "verdict": "AGREE"} for fid in judged]}) == outcome
    [_, row] = await reviews(w)
    if outcome == "pass":
        assert [f["id"] for f in row.verdict["notes"]] == ["F1"]


async def test_a_reviewer_cannot_approve_while_an_earlier_finding_is_still_there(runner_env, tmp_path):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    await fix(w)
    still = {"id": "E1", "action": "maintain", "why": "Unchanged", "cite": {**FIXED_CITE, "file": w.rel}}
    assert await answer(w, {"verdict": "approve", "responses": [still]}) == "started the reviewer, exchange 1"
    assert "no earlier one still there" in (await turns(w))[-2].block
    assert await answer(w, {"verdict": "approve"}) == "held: reviewer_unavailable"  # E1 unanswered: second failure
    assert "answers exactly E1" in (await reviews(w))[-1].verdict["why"]


async def test_changed_goal_words_make_the_next_review_a_full_one(runner_env, tmp_path):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(objective="List the prices, in euros."))
        await s.commit()
    said = await fix(w)
    assert "a check of the fixes" not in said
    [_, row] = await reviews(w)
    assert "fix_check" not in row.request
    assert "## FIX CHECK" not in await brief_of(w, await running(w))
    assert await answer(w, {"verdict": "approve"}) == "started the critic, exchange 1"  # nothing carried to answer


async def test_a_review_frozen_under_reader_three_is_followed_by_a_full_review(runner_env, tmp_path):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    [first] = await reviews(w)
    async with w.db.session() as s:
        await s.execute(
            update(GoalReview).where(GoalReview.id == first.id).values(request={**first.request, "reader": 3})
        )
        await s.commit()
    await fix(w)
    [_, row] = await reviews(w)
    assert "fix_check" not in row.request
    old = GoalReview(request={"reader": 3, "fix_check": {"of": str(first.id), "findings": []}})
    assert review_runs.fix_check(old) is None  # an older reader never reads one


async def test_the_same_candidate_declared_again_starts_no_role_run(runner_env, tmp_path):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    before = await turns(w)
    said, error = await tools(w, arrival_n=4).ready_for_review(summary=SUMMARY, outputs=[w.rel, w.notes])
    assert not error and said.startswith("Candidate 1 of this work did not pass"), said
    assert len(await reviews(w)) == 1 and len(await turns(w)) == len(before)


async def test_a_failed_role_run_of_a_fix_check_is_run_again(runner_env, tmp_path):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    await fix(w)
    r1 = await running(w)
    assert await answer(w, None, status="failed", outcome="failed") == "started the reviewer, exchange 1"
    again = await running(w)
    assert again.run_id != r1.run_id and again.attempt == 2
    assert await answer(w, {"verdict": "approve", "responses": [fixed_e1(w)]}) == "started the critic, exchange 1"


KETTLE = {"file": "", "line": 1, "quote": "kettle,9.99"}


async def test_a_serious_finding_still_disputed_is_carried_with_its_severity(runner_env, tmp_path):  # noqa: F811
    """A review ended with findings while another P1 was still disputed: the fix check carries both, and the disputed
    one keeps its severity, is answered by the reviewer and judged by the critic, and blocks when upheld."""
    w = await ready_one(runner_env, tmp_path)
    kettle = {"id": "F2", "severity": "P1", "claim": "the kettle price is wrong", **KETTLE, "file": w.rel}
    assert await answer(w, {"verdict": "findings", "findings": [{**P1, **BUG, "file": w.rel}, kettle]}) == (
        "started the critic, exchange 1"
    )
    doubt = {"id": "F2", "verdict": "DISAGREE_CONCERN", "why": "9.99 may be right"}
    keep = {"id": "F2", "action": "maintain", "why": "INTENT says 8.99", "cite": {**KETTLE, "file": w.rel}}
    assert (
        await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}, doubt]}) == "started the reviewer, exchange 2"
    )
    for exchange in (2, 3):
        assert (
            await answer(w, {"verdict": "findings", "responses": [keep]}) == f"started the critic, exchange {exchange}"
        )
        nxt = "findings" if exchange == 3 else f"started the reviewer, exchange {exchange + 1}"
        assert await answer(w, {"verdicts": [doubt]}) == nxt
    [first] = await reviews(w)
    assert [f["id"] for f in first.verdict["unresolved"]] == ["F2"]

    await fix(w)
    [_, row] = await reviews(w)
    carried = row.request["fix_check"]["findings"]
    assert [(f["id"], f["was"], f["severity"]) for f in carried] == [("E1", "F1", "P1"), ("E2", "F2", "P1")]
    assert "E2 (P1)" in await brief_of(w, await running(w))
    assert await answer(w, {"verdict": "approve", "responses": [fixed_e1(w)]}) == "started the reviewer, exchange 1"
    assert "answers exactly E1, E2" in (await turns(w))[-2].block  # never passed over
    still = [
        {"id": fid, "action": "maintain", "why": "Unchanged", "cite": {**cite, "file": w.rel}}
        for fid, cite in (("E1", FIXED_CITE), ("E2", KETTLE))
    ]
    assert await answer(w, {"verdict": "findings", "responses": still}) == "started the critic, exchange 1"
    agree = [{"id": fid, "verdict": "AGREE"} for fid in ("E1", "E2")]
    assert await answer(w, {"verdicts": agree}) == "findings"
    [_, row] = await reviews(w)
    assert [(f["id"], f["severity"]) for f in row.verdict["upheld"]] == [("E1", "P1"), ("E2", "P1")]


async def test_more_findings_than_a_fix_check_carries_make_a_full_review(runner_env, tmp_path):  # noqa: F811
    w = await ready_two(runner_env, tmp_path)
    [first] = await reviews(w)
    many = [{**P1, **BUG, "file": w.rel, "id": f"F{n}"} for n in range(1, 22)]
    async with w.db.session() as s:
        await s.execute(
            update(GoalReview).where(GoalReview.id == first.id).values(verdict={**first.verdict, "upheld": many})
        )
        await s.commit()
    said = await fix(w)
    assert "a check of the fixes" not in said  # none of the 21 dropped: the whole work is reviewed again
    [_, row] = await reviews(w)
    assert "fix_check" not in row.request


@pytest.mark.parametrize("reader_read_it, outcome", [(False, "findings"), (True, "pass")])
async def test_a_new_p2_in_a_file_the_first_review_never_finished_blocks(
    runner_env,  # noqa: F811
    tmp_path,
    reader_read_it,
    outcome,
):
    """The first review may end with findings before every file was read. A P2 found in such a file later is its first
    judgement: it blocks as in a full review."""
    w = await ready_one(runner_env, tmp_path)
    notes = len(NOTES) if reader_read_it else 5
    await received(w, await running(w), {w.rel: [[0, len(TEXT)]], w.notes: [[0, notes]]})
    first = {"verdict": "findings", "findings": [{**P1, **BUG, "file": w.rel}]}
    assert await answer(w, first, read=False) == "started the critic, exchange 1"
    assert await answer(w, {"verdicts": [{"id": "F1", "verdict": "AGREE"}]}) == "findings"
    await fix(w)
    brief = await brief_of(w, await running(w))
    assert (f"not read whole then by both roles: {w.notes}" in brief) is not reader_read_it
    new = {"id": "F1", "severity": "P2", "claim": "INTENT says euros", "file": w.notes, "line": 2}
    body = {"findings": [{**new, "quote": "In dollars."}], "responses": [fixed_e1(w)]}
    if not reader_read_it:  # R cannot wave it through with an approval
        assert await answer(w, {"verdict": "approve", **body}) == "started the reviewer, exchange 1"
        assert "approve means no P1 or P2" in (await turns(w))[-2].block
    verdict = "approve" if reader_read_it else "findings"
    assert await answer(w, {"verdict": verdict, **body}) == "started the critic, exchange 1"
    assert await answer(w, {"verdicts": [{"id": fid, "verdict": "AGREE"} for fid in ("E1", "F1")]}) == outcome
