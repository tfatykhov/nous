"""The team review's first step (decision 65de7f90): a task joins the goal's review cycle and moves its revision, and
the lead's ready_for_review freezes finished work as a candidate, refuses unfinished work, and answers a repeat with the
candidate it already froze."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import func, select, update
from test_goal_teams_assign import assign, tools, world

from nous.goals import review_flow
from nous.goals.team_tools import make_team_tools
from nous.storage.models import Goal, GoalReview, GoalReviewCycle, GoalReviewItem, Subtask, TeamTask

pytestmark = pytest.mark.postgres_only


@pytest.fixture(autouse=True)
def no_reviewer(monkeypatch, request):
    """These tests are of the freeze: the reviewer the call starts is test_team_review_runs.py's."""
    if request.module.__name__ == __name__:

        async def nothing(*_args, **_kwargs):
            return None

        monkeypatch.setattr("nous.goals.review_runs.advance", nothing)


SUMMARY = "Listed every kettle price from the notes in prices.csv. Prices are in USD, rounded to cents."


async def finish_runs(w, outcome: str = "completed", *, n: int | None = None) -> None:
    """The runs of the goal's build tasks that are still going (or of task ``n`` of the session only) end: completed,
    or failed. A run that ended keeps its outcome."""
    status = "completed" if outcome == "completed" else "failed"
    runs = select(TeamTask.run_id).where(
        TeamTask.agent_id == w.agent,
        TeamTask.goal_id == w.goal.id,
        TeamTask.purpose == "build",
        TeamTask.run_id.is_not(None),
    )
    if n is not None:
        runs = runs.where(TeamTask.session_id == w.row.id, TeamTask.n == n)
    async with w.db.session() as s:
        await s.execute(
            update(Subtask)
            .where(Subtask.id.in_(runs), *([] if n is not None else [Subtask.status.in_(("pending", "running"))]))
            .values(status=status, final_outcome=outcome)
        )
        await s.commit()


def out_file(w, n: int, name: str, text: str) -> str:
    rel = f"intentions/{w.root.id}/tasks/{n}/out/{name}"
    path = Path(w.env.settings.workspace_dir, *rel.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return rel


async def cycle_of(w) -> GoalReviewCycle | None:
    async with w.db.session() as s:
        return await s.scalar(
            select(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id, GoalReviewCycle.current.is_(True))
        )


async def reviews(w) -> list[GoalReview]:
    async with w.db.session() as s:
        return list(
            await s.scalars(  # a generation counts within its cycle: a restarted cycle starts at 1 again
                select(GoalReview)
                .where(GoalReview.goal_id == w.goal.id)
                .order_by(GoalReview.cycle_n, GoalReview.generation)
            )
        )


async def test_a_task_joins_the_cycle_and_moves_its_revision(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    assert "ready_for_review" in make_team_tools(tools(w))
    said, error = await assign(w)
    assert not error, said
    cycle = await cycle_of(w)
    assert (cycle.n, cycle.rev, cycle.state, cycle.sched_date) == (1, 1, "open", None)
    async with w.db.session() as s:
        task = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id))
    assert (task.cycle_n, task.purpose) == (1, "build")
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Read more")
    assert not error, said
    assert (await cycle_of(w)).rev == 2


async def test_ready_freezes_finished_work_and_a_repeat_gets_the_same_candidate(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)
    rel = out_file(w, 1, "prices.csv", "kettle,9.99\n")
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert error and "task 1 is queued" in said and "Nothing was frozen" in said
    assert await reviews(w) == []
    await finish_runs(w)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[f"intentions/{w.root.id}/tasks/1/out/"])
    assert not error and "Candidate 1 is frozen (1 files, 0 commits)" in said, said
    [first] = await reviews(w)
    assert (first.state, first.generation, first.round, first.rev, first.cases) == ("queued", 1, 1, 1, [])
    assert first.criteria_rev == review_flow.intent_hash(w.goal) and len(first.digest) == 64
    assert first.request["summary"] == SUMMARY and first.request["intent"]["done_when"] == w.goal.done_when
    async with w.db.session() as s:
        [item] = (await s.scalars(select(GoalReviewItem).where(GoalReviewItem.review_id == first.id))).all()
    assert (item.name, item.sha256) == (rel, hashlib.sha256(b"kettle,9.99\n").hexdigest())
    snapshot = Path(tmp_path, *item.snapshot_path.split("/"))
    assert snapshot.read_bytes() == b"kettle,9.99\n" and item.snapshot_path.startswith(
        f"{review_flow.REVIEWS_DIR}/{w.goal.id}/"
    )

    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[f"intentions/{w.root.id}/tasks/1/out/"])
    assert not error and said == "Candidate 1 of this work is frozen and queued for the review.", said
    assert len(await reviews(w)) == 1
    assert (
        len(list(Path(tmp_path, review_flow.REVIEWS_DIR, str(w.goal.id)).iterdir())) == 1
    )  # the repeat's copy is gone

    out_file(w, 1, "prices.csv", "kettle,10.49\n")  # the work changed: a new candidate, the old one stale
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert not error and "Candidate 2" in said
    assert [(r.generation, r.state, r.round) for r in await reviews(w)] == [(1, "stale", 1), (2, "queued", 1)]


async def test_a_new_task_makes_the_queued_candidate_stale(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)
    await finish_runs(w)
    await tools(w).ready_for_review(summary=SUMMARY)
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Read more")
    assert not error, said
    [review] = await reviews(w)
    assert review.state == "stale"
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert error and "task 2 is queued" in said


async def test_a_failed_task_blocks_until_it_is_redone(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)
    await finish_runs(w, "errored")
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert error and "task 1 is failed" in said
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Read again", continues=1)
    assert not error, said
    await finish_runs(w, n=2)  # the redo completes; the first run stays failed
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert not error and "Candidate 1" in said, said


async def test_report_only_work_with_no_task_may_be_reviewed(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert not error and "Candidate 1 is frozen (0 files, 0 commits)" in said
    assert (await cycle_of(w)).rev == 0


@pytest.mark.parametrize(
    ("args", "words"),
    [
        ({"summary": "  "}, "the report text is empty"),
        ({"summary": "x" * 4001}, "more than the 4000 a note keeps"),
        ({"summary": SUMMARY, "outputs": ["notes/elsewhere.txt"]}, "an output must be under intentions/<root>/tasks/"),
        ({"summary": SUMMARY, "outputs": ["{root}/tasks/shared/out/a.txt"]}, "of a task of this work that ran"),
        ({"summary": SUMMARY, "outputs": ["{root}/tasks/1/inputs/input-1"]}, "inputs/ are what it was given"),
        ({"summary": SUMMARY, "outputs": ["{root}/tasks/1/out/missing.txt"]}, "there is no such file"),
        ({"summary": SUMMARY, "outputs": ["{root}/tasks/9/out/"]}, "of a task of this work that ran"),
        (
            {"summary": SUMMARY, "commits": [{"repo": "me/other", "base": "a" * 40, "head": "b" * 40}]},
            "not a repository",
        ),
        ({"summary": SUMMARY, "commits": [{"repo": "me/site", "base": "main", "head": "b" * 40}]}, "full 40-character"),
    ],
)
async def test_what_ready_for_review_refuses(runner_env, tmp_path, args, words):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)  # task 1 ran: its folder may hold outputs
    await finish_runs(w)
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(sandbox_repositories=["me/site"]))
        await s.commit()
    root = f"intentions/{w.root.id}"
    args = {k: [o.replace("{root}", root) for o in v] if k == "outputs" else v for k, v in args.items()}
    said, error = await tools(w).ready_for_review(**args)
    assert error and words in said, said
    assert await reviews(w) == []
    assert not [p for p in Path(tmp_path, review_flow.REVIEWS_DIR).rglob("*") if p.is_file()]


async def test_a_named_commit_of_the_goal_is_recorded(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(sandbox_repositories=["me/site"]))
        await s.commit()
    commit = {"repo": "me/site", "base": "a" * 40, "head": "b" * 40}
    said, error = await tools(w).ready_for_review(summary=SUMMARY, commits=[commit])
    assert not error and "1 commits" in said
    [review] = await reviews(w)
    assert review.request["commits"] == [commit]


async def test_switched_off_the_tool_is_not_offered_and_a_task_joins_no_cycle(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    monkeypatch.setattr(review_flow, "enabled", lambda settings: False)
    assert "ready_for_review" not in make_team_tools(tools(w))
    said, error = await assign(w)
    assert not error, said
    assert await cycle_of(w) is None
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert error and "switched off" in said
    monkeypatch.undo()  # switched on again: the session's task joins the cycle at the lead's call
    await finish_runs(w)
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert not error, said
    async with w.db.session() as s:
        task = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id))
    assert task.cycle_n == 1


def test_files_changed_sees_an_edit_an_addition_and_a_removal(tmp_path):
    root = "11111111-1111-4111-8111-111111111111"
    folder = Path(tmp_path, "intentions", root, "tasks", "1", "out")
    folder.mkdir(parents=True)
    Path(folder, "a.txt").write_bytes(b"a")
    outputs = [f"intentions/{root}/tasks/1/out/"]
    items = {f"intentions/{root}/tasks/1/out/a.txt": hashlib.sha256(b"a").hexdigest()}
    made_by = {(root, "1")}
    assert review_flow.files_changed(str(tmp_path), outputs, made_by, items) is None
    Path(folder, "b.txt").write_bytes(b"b")
    said = review_flow.files_changed(str(tmp_path), outputs, made_by, items)
    assert said == "the named outputs gained or lost a file"
    Path(folder, "b.txt").unlink()
    Path(folder, "a.txt").write_bytes(b"A")
    assert review_flow.files_changed(str(tmp_path), outputs, made_by, items) == "frozen file 1 changed"
    Path(folder, "a.txt").unlink()
    assert review_flow.files_changed(str(tmp_path), outputs, made_by, items) is not None


def test_the_intent_leaves_out_only_the_handoff_the_receipt_confirms():
    artifact = "tasks/2/out/kept-1-prices.csv"
    goal = Goal(
        title="Prices",
        objective="Know the prices",
        done_when="A CSV of prices is sent to me on Telegram",
        delivery_rule={"step_id": "s3", "required_steps": ["s2"], "artifact_path": artifact},
        plan=[
            {"id": "s2", "text": "Build the CSV"},
            {"id": "s3", "text": "Make a UTF-8 CSV and send it", "waits_for": ["s2"]},
        ],
    )
    said = review_flow.intent(goal)
    assert (said["title"], said["objective"], said["done_when"]) == (goal.title, goal.objective, goal.done_when)
    [excluded] = said["excluded"]
    assert set(excluded) == {"step_id", "action", "why"} and artifact in excluded["action"]
    assert "UTF-8" not in str(said)  # the designated step's own text, mixed as it is, stays work to review


async def stale(w, review: GoalReview, *, rev: bool = True) -> str | None:
    async with w.db.session() as s:
        goal = await s.get(Goal, w.goal.id, populate_existing=True)
        cycle = await review_flow.current_cycle(s, w.agent, w.goal.id)
        return await review_flow.stale_reason(s, w.env.settings, review, goal, cycle, rev=rev)


async def test_the_frozen_candidate_goes_stale_on_an_edit_a_task_or_new_goal_words(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)
    rel = out_file(w, 1, "prices.csv", "kettle,9.99\n")
    await finish_runs(w)
    await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    [review] = await reviews(w)
    assert await stale(w, review) is None
    out_file(w, 1, "prices.csv", "kettle,1.00\n")
    assert await stale(w, review) == "frozen file 1 changed"
    out_file(w, 1, "prices.csv", "kettle,9.99\n")  # changed back: the same bytes are the same candidate
    assert await stale(w, review) is None
    await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Deploy")
    assert await stale(w, review) == "the team's work changed after it was frozen"
    assert await stale(w, review, rev=False) is None  # what was reviewed is unchanged
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(done_when="Every price, in EUR"))
        await s.commit()
    assert await stale(w, review, rev=False) == "the goal's words changed after the work was frozen"


async def passed(w) -> None:
    """The latest candidate passed its review (as slice (b)'s reviewer records it); earlier ones keep their state."""
    latest = (await reviews(w))[-1]
    async with w.db.session() as s:
        await s.execute(
            update(GoalReview)
            .where(GoalReview.id == latest.id)
            .values(state="pass", model="claude-x", verdict={}, decided_at=func.now())
        )
        await s.commit()


async def test_a_delivery_task_waits_for_the_pass_and_leaves_the_reviewed_work_alone(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)
    await finish_runs(w)
    await tools(w).ready_for_review(summary=SUMMARY)
    deliver = {"on": tools(w, arrival_n=2), "member": "Uploader", "title": "Upload it", "purpose": "delivery"}
    said, error = await assign(w, **deliver)
    assert error and "deliver after the review passes" in said and len(await reviews(w)) == 1
    await passed(w)
    said, error = await assign(w, **deliver)
    assert not error, said
    async with w.db.session() as s:
        task = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.n == 2))
    assert (task.purpose, task.cycle_n) == ("delivery", 1)
    [review] = await reviews(w)
    assert (await cycle_of(w)).rev == review.rev == 1 and await stale(w, review) is None
    said, error = await assign(w, on=tools(w, arrival_n=3), member="Fixer", title="One more change")
    assert not error, said
    assert await stale(w, review) == "the team's work changed after it was frozen"


@pytest.mark.parametrize("args", [{"purpose": "review"}, {"purpose": "anything"}, {"review": True}])
async def test_a_lead_cannot_give_out_a_review(runner_env, tmp_path, args):  # noqa: F811
    w = await world(runner_env, tmp_path)
    said, error = await assign(w, **args)
    assert error and ("purpose is build or delivery" in said or "no argument named review" in said), said
    assert await cycle_of(w) is None
