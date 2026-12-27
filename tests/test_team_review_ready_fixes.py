"""The fixes to the team review's first step after its review (Codex, 2026-12-16; decision 65de7f90): a slow freeze
never replaces newer work, an old PASS never survives changed work, redo chains, a delivery only of fresh passed work,
the selection in the candidate's identity, the folders an output may be in, and the one action out of scope."""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from pathlib import Path

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import func, select, update
from test_goal_teams_assign import assign, tools, world
from test_team_review_ready import SUMMARY, cycle_of, finish_runs, out_file, passed, reviews, stale

from nous.goals import review_flow
from nous.storage.models import Goal, GoalReviewItem, GoalSession, Intention, Subtask, TeamTask

pytestmark = pytest.mark.postgres_only


@pytest.fixture(autouse=True)
def no_reviewer(monkeypatch):
    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr("nous.goals.review_runs.advance", nothing)


async def built(w, text: str = "kettle,9.99\n") -> str:
    said, error = await assign(w)
    assert not error, said
    rel = out_file(w, 1, "prices.csv", text)
    await finish_runs(w)
    return rel


def during_freeze(monkeypatch, step) -> None:
    """``step`` (a coroutine function) runs on the loop once, after the first freeze copied the files and before the
    call takes its locks again."""
    loop = asyncio.get_running_loop()
    original = review_flow.freeze
    done = []

    def freeze(*args, **kwargs):
        items = original(*args, **kwargs)
        if not done:
            done.append(True)
            asyncio.run_coroutine_threadsafe(step(), loop).result(timeout=60)
        return items

    monkeypatch.setattr(review_flow, "freeze", freeze)


async def run_state(w, n: int, status: str, outcome: str | None) -> None:
    async with w.db.session() as s:
        task = await s.scalar(
            select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.session_id == w.row.id, TeamTask.n == n)
        )
        await s.execute(update(Subtask).where(Subtask.id == task.run_id).values(status=status, final_outcome=outcome))
        await s.commit()


# ---- 2: a slow freeze --------------------------------------------------------------------------------------------


async def test_a_freeze_that_lost_the_race_never_stales_the_winner(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)

    async def other():
        said, error = await tools(w, arrival_n=2).ready_for_review(summary="Another summary.", outputs=[rel])
        assert not error, said

    during_freeze(monkeypatch, other)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert error and "changed while it was frozen" in said, said
    [winner] = await reviews(w)
    assert (winner.state, winner.request["summary"]) == ("queued", "Another summary.")
    assert len(list(Path(tmp_path, review_flow.REVIEWS_DIR, str(w.goal.id)).iterdir())) == 1  # the loser's copy is gone


async def test_two_identical_calls_give_one_candidate(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)

    async def same():
        said, error = await tools(w, arrival_n=2).ready_for_review(summary=SUMMARY, outputs=[rel])
        assert not error and "Candidate 1 is frozen" in said, said

    during_freeze(monkeypatch, same)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert not error and said == "Candidate 1 of this work is frozen and queued for the review.", said
    assert [r.state for r in await reviews(w)] == ["queued"]


@pytest.mark.parametrize("meanwhile", ["task", "edit", "pause", "off"])
async def test_what_changes_during_the_freeze_refuses_it(runner_env, tmp_path, monkeypatch, meanwhile):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)

    async def change():
        if meanwhile == "task":
            said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Read more")
            assert not error, said
        elif meanwhile == "edit":
            out_file(w, 1, "prices.csv", "kettle,1.00\n")
        elif meanwhile == "pause":
            await w.store.pause(w.goal.id, actor="owner")
        else:
            w.env.settings._goal_review_enabled = False

    during_freeze(monkeypatch, change)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    words = {"task": "changed while it was frozen", "edit": "changed while it was frozen", "pause": "paused"}
    assert error and words.get(meanwhile, "switched the review off") in said, said
    assert await reviews(w) == []


# ---- 3: an old PASS and changed work -----------------------------------------------------------------------------


async def test_work_built_while_the_review_was_off_voids_the_old_pass(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert not error, said
    await passed(w)
    w.env.settings._goal_review_enabled = False
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Change the prices")
    assert not error, said
    await finish_runs(w)
    w.env.settings._goal_review_enabled = True
    deliver = {"on": tools(w, arrival_n=3), "member": "Uploader", "title": "Upload it", "purpose": "delivery"}
    said, error = await assign(w, **deliver)
    assert error and "the team's work changed after it was frozen" in said, said  # the OFF build joined: rev moved
    said, error = await tools(w, arrival_n=4).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert not error and "Candidate 2 is frozen" in said, said
    assert [r.state for r in await reviews(w)] == ["pass", "queued"]


async def test_a_task_run_again_makes_the_candidate_stale_though_rev_did_not_move(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    [review] = await reviews(w)
    assert await stale(w, review) is None
    async with w.db.session() as s:
        task = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.n == 1))
        await s.execute(update(Subtask).where(Subtask.id == task.run_id).values(result="another result"))
        await s.commit()
    assert await stale(w, review) == "a task of the work ran again or ended otherwise after it was frozen"


async def test_unbound_work_of_an_earlier_session_joins_the_cycle(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    w.env.settings._goal_review_enabled = False
    rel = await built(w)  # session 1, review off: no cycle
    assert await cycle_of(w) is None
    async with w.db.session() as s:
        await s.execute(
            update(GoalSession).where(GoalSession.id == w.row.id).values(ended_at=func.now(), outcome="interrupted")
        )
        await s.execute(update(Intention).where(Intention.root_id == w.root.id).values(state="closed"))
        await s.commit()
    root_id = await w.driver.start_session(w.goal.id, trigger="run_now")
    assert root_id is not None
    async with w.db.session() as s:
        w.row = await s.scalar(select(GoalSession).where(GoalSession.root_id == root_id))
        w.root = await s.get(Intention, root_id)
    w.env.settings._goal_review_enabled = True
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert not error and "Candidate 1 is frozen (1 files" in said, said
    async with w.db.session() as s:
        first = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id))
    assert first.cycle_n == 1 and (await cycle_of(w)).rev == 1  # it joined, and that changed the work once


# ---- 4: redo chains ----------------------------------------------------------------------------------------------


async def test_a_done_redo_never_hides_work_still_going(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Read again", continues=1)
    assert not error, said
    await run_state(w, 2, "completed", "completed")
    for status in ("running", "pending"):
        await run_state(w, 1, status, None)
        said, error = await tools(w).ready_for_review(summary=SUMMARY)
        assert error and "task 1 is " in said, said


async def test_a_failed_redo_chain_is_settled_by_its_done_end(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)
    await run_state(w, 1, "failed", "errored")
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Again", continues=1)
    assert not error, said
    await run_state(w, 2, "failed", "errored")
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert error and "task 1 is failed" in said and "task 2 is failed" in said, said
    said, error = await assign(w, on=tools(w, arrival_n=3), member="Reader 3", title="Once more", continues=2)
    assert not error, said
    await run_state(w, 3, "completed", "completed")
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert not error and "Candidate 1" in said, said
    async with w.db.session() as s:
        outcomes = (
            await s.execute(
                select(TeamTask.n, Subtask.final_outcome)
                .join(Subtask, Subtask.id == TeamTask.run_id)
                .where(TeamTask.goal_id == w.goal.id, TeamTask.purpose == "build")
                .order_by(TeamTask.n)
            )
        ).all()
    assert [tuple(r) for r in outcomes] == [(1, "errored"), (2, "errored"), (3, "completed")]  # kept as they were


def test_a_replacement_that_is_itself_open_settles_nothing():
    from types import SimpleNamespace

    from nous.goals.team_work import TaskView

    def view(n, status, outcome=None, continues=None):
        task = SimpleNamespace(
            n=n, continues_n=continues, not_started=None, run_id=n, lost_runs=0, root_id="r", dropped_at=None, after=[]
        )
        return 1, TaskView(task, SimpleNamespace(status=status, final_outcome=outcome))  # type: ignore[arg-type]

    tasks = [view(1, "failed", "errored"), view(2, "running", None, 1)]
    assert review_flow.unready(tasks, 1) == [
        "task 1 is failed: its redo, task 2, is working",
        "task 2 is working",
    ]


# ---- 5: a delivery of fresh passed work only ---------------------------------------------------------------------


@pytest.mark.parametrize("change", ["file", "words"])
async def test_a_delivery_is_refused_when_the_passed_work_changed(runner_env, tmp_path, change):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    await passed(w)
    if change == "file":
        out_file(w, 1, "prices.csv", "kettle,0.01\n")
    else:
        async with w.db.session() as s:
            await s.execute(update(Goal).where(Goal.id == w.goal.id).values(done_when="Every price, in EUR"))
            await s.commit()
    deliver = {"on": tools(w, arrival_n=2), "member": "Uploader", "title": "Upload it", "purpose": "delivery"}
    said, error = await assign(w, **deliver)
    assert error and "the work that passed its review changed" in said, said


async def test_a_retry_keeps_its_purpose(runner_env, tmp_path):  # noqa: F811
    from team_support import team_task

    w = await world(runner_env, tmp_path)
    async with w.db.session() as s:  # a build task the check stopped: it may be tried again
        s.add(team_task(w, w.goal, w.row, None, 1, not_started="found", assign_key="0:1", member="Reader 1"))
        await s.commit()
    said, error = await assign(w, task=1, purpose="delivery")
    assert error and "a retry keeps its purpose" in said, said


async def test_a_waiting_delivery_is_checked_again_when_it_starts(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    await passed(w)
    first = {"on": tools(w, arrival_n=2), "member": "Uploader", "title": "Upload it", "purpose": "delivery"}
    said, error = await assign(w, **first)
    assert not error, said
    later = {"on": tools(w, arrival_n=3), "member": "Poster", "title": "Post it", "purpose": "delivery", "after": [2]}
    said, error = await assign(w, **later)
    assert not error and "waits" in said.lower(), said
    out_file(w, 1, "prices.csv", "kettle,0.01\n")
    await run_state(w, 2, "completed", "completed")
    said = await tools(w, arrival_n=4).start_ready()
    assert "Task 3 (Poster) will not be started" in said and "changed" in said, said


# ---- 6: what was selected is part of the candidate ---------------------------------------------------------------


async def test_a_folder_and_the_file_it_holds_are_different_candidates(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    folder = rel.rsplit("/", 1)[0] + "/"
    item = review_flow.Item(rel, hashlib.sha256(b"kettle,9.99\n").hexdigest(), 12, "x")
    file_only = review_flow.candidate_digest([item], SUMMARY, [], "c", [rel])
    assert file_only != review_flow.candidate_digest([item], SUMMARY, [], "c", [folder])
    await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    await passed(w)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[folder])
    assert not error and "Candidate 2 is frozen" in said, said  # not the file's pass
    folder_review = (await reviews(w))[-1]
    out_file(w, 1, "b.csv", "teapot,19.50\n")
    assert await stale(w, folder_review) == "the named outputs gained or lost a file"


# ---- 7: the folders an output may be in, and the copies ----------------------------------------------------------


async def test_only_the_folders_of_tasks_of_this_work_hold_outputs(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await built(w)
    foreign = "22222222-2222-4222-8222-222222222222"
    cases = {
        f"intentions/{foreign}/tasks/1/out/x.txt": "of a task of this work that ran",
        f"intentions/{w.root.id}/tasks/7/out/x.txt": "of a task of this work that ran",  # no task 7: an orphan folder
        f"intentions/{w.root.id}/tasks/01/out/x.txt": "of a task of this work that ran",
        f"intentions/{w.root.id}/tasks/notes/x.txt": "of a task of this work that ran",
        f"intentions/{w.root.id}/tasks/shared/out/x.txt": "of a task of this work that ran",
    }
    for rel, words in cases.items():
        path = Path(tmp_path, *rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
        assert error and words in said, (rel, said)
    assert await reviews(w) == []


async def test_a_hard_linked_output_is_refused(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    os.link(Path(tmp_path, *rel.split("/")), Path(tmp_path, "elsewhere.csv"))
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert error and "linked file" in said, said


async def test_a_link_on_the_way_to_the_copies_is_never_followed(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    outside = Path(tmp_path.parent, f"{tmp_path.name}-outside")
    outside.mkdir()
    # Match the private directory the review creates, regardless of the test process umask.
    Path(tmp_path, review_flow.REVIEWS_DIR).mkdir(mode=0o700)
    try:
        os.symlink(outside, Path(tmp_path, review_flow.REVIEWS_DIR, str(w.goal.id)), target_is_directory=True)
    except OSError:
        pytest.skip("this machine makes no symbolic links")
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert error and "a link or not a folder" in said, said
    assert not list(outside.iterdir())


async def test_an_altered_copy_makes_the_candidate_stale(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    [review] = await reviews(w)
    async with w.db.session() as s:
        item = await s.scalar(select(GoalReviewItem).where(GoalReviewItem.review_id == review.id))
    Path(tmp_path, *item.snapshot_path.split("/")).write_bytes(b"kettle,0.01\n")
    assert await stale(w, review) == "the copy of frozen file 1 changed"


def test_names_too_long_or_differing_only_in_case_are_refused():
    with pytest.raises(review_flow.NotReady, match="longer than 255"):
        review_flow.check_names(["a/" + "x" * 254])
    with pytest.raises(review_flow.NotReady, match="differ only in case"):
        review_flow.check_names(["out/Prices.csv", "out/prices.csv"])
    review_flow.check_names(["out/a.csv", "out/b.csv"])


async def test_the_lead_drops_a_failed_task_of_an_earlier_session(runner_env, tmp_path):  # noqa: F811
    from nous.goals.team_tools import make_team_tools
    from nous.storage.models import GoalJournal

    w = await world(runner_env, tmp_path)
    await assign(w)
    await run_state(w, 1, "failed", "errored")
    async with w.db.session() as s:
        await s.execute(
            update(GoalSession).where(GoalSession.id == w.row.id).values(ended_at=func.now(), outcome="interrupted")
        )
        await s.execute(update(Intention).where(Intention.root_id == w.root.id).values(state="closed"))
        await s.commit()
    root_id = await w.driver.start_session(w.goal.id, trigger="run_now")
    async with w.db.session() as s:
        w.row = await s.scalar(select(GoalSession).where(GoalSession.root_id == root_id))
        w.root = await s.get(Intention, root_id)
    assert "task_drop" in make_team_tools(tools(w))
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert error and "task 1 of session 1 is failed: drop it with task_drop(session=1, task=1" in said, said
    rev = (await cycle_of(w)).rev
    said, error = await tools(w).task_drop(
        session=1, task=1, why="The source site was down; task 1 of this session redoes it."
    )
    assert not error and said.startswith("Task 1 of session 1 is dropped"), said
    assert (await cycle_of(w)).rev == rev + 1
    said, error = await tools(w).task_drop(session=1, task=1, why="again")
    assert not error and "dropped already" in said
    said, error = await tools(w).ready_for_review(summary=SUMMARY)
    assert not error and "Candidate 1" in said, said
    async with w.db.session() as s:
        texts = list(await s.scalars(select(GoalJournal.text).where(GoalJournal.goal_id == w.goal.id)))
    assert any("The lead dropped task 1 of session 1" in text for text in texts)


async def test_only_a_task_that_ended_without_its_work_can_be_dropped(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)
    said, error = await tools(w).task_drop(task=1, why="not needed")
    assert error and "task 1 is queued: only a task that ended without its work" in said, said
    said, error = await tools(w).task_drop(task=7, why="x")
    assert error and "task 7 is not a build task" in said, said
    said, error = await tools(w).task_drop(task=1, why="")
    assert error and "why is required" in said, said
    w.env.settings._goal_review_enabled = False
    said, error = await tools(w).task_drop(task=1, why="x")
    assert error and "switched off" in said, said


# ---- round 2 (Codex, 2026-12-16) ---------------------------------------------------------------------------------


async def next_session(w) -> None:
    """The session ends and the goal's next one starts; ``w`` follows it."""
    async with w.db.session() as s:
        await s.execute(
            update(GoalSession).where(GoalSession.id == w.row.id).values(ended_at=func.now(), outcome="interrupted")
        )
        await s.execute(update(Intention).where(Intention.root_id == w.root.id).values(state="closed"))
        await s.commit()
    root_id = await w.driver.start_session(w.goal.id, trigger="run_now")
    assert root_id is not None
    async with w.db.session() as s:
        w.row = await s.scalar(select(GoalSession).where(GoalSession.root_id == root_id))
        w.root = await s.get(Intention, root_id)


async def drop_lines(w, n: int) -> int:
    from nous.storage.models import GoalJournal

    async with w.db.session() as s:
        texts = list(await s.scalars(select(GoalJournal.text).where(GoalJournal.goal_id == w.goal.id)))
    return sum(f"The lead dropped task {n}" in text for text in texts)


@pytest.mark.parametrize("with_pass", [False, True])
async def test_a_failed_build_of_the_review_off_can_be_dropped(runner_env, tmp_path, with_pass):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = None
    if with_pass:
        rel = await built(w)
        await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
        await passed(w)
    w.env.settings._goal_review_enabled = False
    n = 2 if with_pass else 1
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Read more")
    assert not error, said
    await run_state(w, n, "failed", "errored")
    await next_session(w)
    w.env.settings._goal_review_enabled = True
    rev = None if not with_pass else (await cycle_of(w)).rev
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel] if rel else [])
    assert error and f"task {n} of session 1 is failed" in said, said
    assert (None if not with_pass else (await cycle_of(w)).rev) == rev  # the refusal kept nothing
    said, error = await tools(w).task_drop(session=1, task=n, why="The source was down; nothing needs it.")
    assert not error and said.startswith(f"Task {n} of session 1 is dropped"), said
    assert (await cycle_of(w)).rev == (1 if rev is None else rev + 1)  # taken in and dropped: one change
    said, error = await tools(w).task_drop(session=1, task=n, why="again")
    assert not error and "dropped already" in said, said
    assert await drop_lines(w, n) == 1
    said, error = await tools(w, arrival_n=3).ready_for_review(summary=SUMMARY, outputs=[rel] if rel else [])
    assert not error and f"Candidate {2 if with_pass else 1} is frozen" in said, said


async def test_a_new_day_never_drops_yesterdays_task(runner_env, tmp_path):  # noqa: F811
    from datetime import date

    w = await world(runner_env, tmp_path)
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(daily_at_minute=540))
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(sched_date=date(2026, 12, 14)))
        await s.commit()
    await assign(w)
    await run_state(w, 1, "failed", "errored")
    assert (await cycle_of(w)).sched_date == date(2026, 12, 14)
    async with w.db.session() as s:  # the lead of the next day, before its first assignment or ready
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(sched_date=date(2026, 12, 15)))
        await s.commit()
    said, error = await tools(w).task_drop(task=1, why="Yesterday's.")
    assert error and "task 1 is not a build task of this goal's work under review" in said, said
    cycle = await cycle_of(w)
    assert (cycle.n, cycle.sched_date, cycle.rev) == (1, date(2026, 12, 14), 1)  # nothing changed
    async with w.db.session() as s:
        task = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.n == 1))
    assert task.dropped_at is None and await drop_lines(w, 1) == 0
    async with w.db.session() as s:  # the same day: it is dropped
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(sched_date=date(2026, 12, 14)))
        await s.commit()
    said, error = await tools(w).task_drop(task=1, why="The same day.")
    assert not error and said.startswith("Task 1 is dropped"), said


async def test_the_switch_turned_off_while_the_drop_waits_drops_nothing(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)
    await run_state(w, 1, "failed", "errored")
    rev = (await cycle_of(w)).rev
    lead = tools(w)
    original = lead._locked

    async def locked(s):
        got = await original(s)
        w.env.settings._goal_review_enabled = False  # the owner's switch, while the call held the locks
        return got

    lead._locked = locked
    said, error = await lead.task_drop(task=1, why="Not needed.")
    assert error and "switched off" in said, said
    async with w.db.session() as s:
        task = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.n == 1))
    assert task.dropped_at is None and (await cycle_of(w)).rev == rev and await drop_lines(w, 1) == 0


async def test_a_drop_after_a_pass_over_a_redo_voids_the_pass_once(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await assign(w)
    await run_state(w, 1, "failed", "errored")
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Read again", continues=1)
    assert not error, said
    rel = out_file(w, 2, "prices.csv", "kettle,9.99\n")
    await run_state(w, 2, "completed", "completed")
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert not error, said
    await passed(w)
    said, error = await tools(w).task_drop(task=1, why="Task 2 redid it.")
    assert not error, said
    deliver = {"on": tools(w, arrival_n=3), "member": "Uploader", "title": "Upload it", "purpose": "delivery"}
    said, error = await assign(w, **deliver)
    assert error and "the work that passed its review changed" in said, said
    rev = (await cycle_of(w)).rev
    said, error = await tools(w).task_drop(task=1, why="Again.")
    assert not error and "dropped already" in said, said
    assert (await cycle_of(w)).rev == rev and await drop_lines(w, 1) == 1


@pytest.mark.parametrize("change", ["result", "copy"])
async def test_a_stale_pass_is_frozen_again_not_answered(runner_env, tmp_path, change):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    await passed(w)
    [first] = await reviews(w)
    if change == "result":  # only the result: the candidate's files and digest are the same
        async with w.db.session() as s:
            task = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.n == 1))
            await s.execute(update(Subtask).where(Subtask.id == task.run_id).values(result="another result"))
            await s.commit()
    else:
        async with w.db.session() as s:
            item = await s.scalar(select(GoalReviewItem).where(GoalReviewItem.review_id == first.id))
        Path(tmp_path, *item.snapshot_path.split("/")).write_bytes(b"damaged\n")
    said, error = await tools(w, arrival_n=2).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert not error and "Candidate 2 is frozen" in said, said
    assert [r.state for r in await reviews(w)] == ["pass", "queued"]
    said, error = await tools(w, arrival_n=3).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert not error and said == "Candidate 2 of this work is frozen and queued for the review.", said


async def test_an_edit_while_the_call_waits_for_its_locks_refuses_it(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    original = review_flow.candidate_digest

    def digest(*args, **kwargs):  # after the copy was checked, before the locks are taken again
        out_file(w, 1, "prices.csv", "kettle,0.01\n")
        return original(*args, **kwargs)

    monkeypatch.setattr(review_flow, "candidate_digest", digest)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert error and "changed while it was frozen (frozen file 1 changed)" in said, said
    assert await reviews(w) == []


async def test_a_retry_continues_only_an_earlier_task(runner_env, tmp_path):  # noqa: F811
    from team_support import team_task

    w = await world(runner_env, tmp_path)
    async with w.db.session() as s:  # a build task the check stopped: it may be tried again
        s.add(team_task(w, w.goal, w.row, None, 1, not_started="found", assign_key="0:1", member="Reader 1"))
        await s.commit()
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Read again")
    assert not error, said
    said, error = await assign(w, on=tools(w, arrival_n=3), task=1, continues=2)
    assert error and "task 1 can only continue a task that came before it" in said, said


def test_a_stored_edge_to_a_later_task_settles_nothing():
    from types import SimpleNamespace

    from nous.goals.team_work import TaskView

    def view(n, status, outcome=None, continues=None):
        task = SimpleNamespace(
            n=n, continues_n=continues, not_started=None, run_id=n, lost_runs=0, root_id="r", dropped_at=None
        )
        return 1, TaskView(task, SimpleNamespace(status=status, final_outcome=outcome))  # type: ignore[arg-type]

    tasks = [view(1, "completed", "completed", continues=2), view(2, "failed", "errored")]
    assert review_flow.unready(tasks, 1) == [
        "task 2 is failed: redo it with continues, or drop it with task_drop(task=2, why=...)"
    ]


def test_no_restricted_write_reaches_the_frozen_copies(tmp_path):
    """The copies' root has a hidden name: write_file and the lineage shell of a turn, the owner's extra folders, a
    member's own folder and a task's inputs all refuse it, so no such turn can put a link in place of a folder of it."""
    from nous import team_task
    from nous.api.execution_context import ExecutionContext
    from nous.api.tool_policy import _write_path_allowed, lineage_bash_allowed
    from nous.config import lineage_write_dir_resolved

    root = uuid.uuid4()
    base = {"kind": "subtask", "session_id": "s", "authority": "internal_only"}
    lineage = ExecutionContext(**base, intention_id=root, root_intention_id=root)
    member = ExecutionContext(  # a team task's run: its one folder
        **base, intention_id=root, root_intention_id=root, team_task=team_task.TeamTask(uuid.uuid4(), root, 1, 1000)
    )
    ws, top = str(tmp_path), review_flow.REVIEWS_DIR
    copy = f"{top}/g/r/x.txt"
    extra = [top, f"{top}/g"]
    commands = (f"touch {copy}", f"mkdir -p {top}/g", f"cp a.txt {copy}", f"echo x > {copy}", f"ln -s / {top}/g")
    for ctx in (lineage, member):
        for path in (copy, f"{tmp_path}/{copy}", f"intentions/{root}/../../{copy}"):
            assert not _write_path_allowed(ctx, {"path": path}, ws, lineage_shell=True, extra_write_dirs=extra), path
        for command in commands:
            assert not lineage_bash_allowed(ctx, command, workspace_dir=ws, extra_write_dirs=extra), command
    assert all(lineage_write_dir_resolved(ws, entry)[0] is None for entry in extra)
    for folder in (
        team_task.WriteFolder(("intentions", str(root), "tasks", "1"), "inputs"),
        team_task.WriteFolder((top,), "x"),
    ):
        assert not team_task.may_write(folder, copy, ws)
    with pytest.raises(team_task.PathRefused, match="hidden"):
        team_task._workspace_path(copy, ws)


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="this platform has no owners and modes of folders")
async def test_the_copies_root_is_private_or_refused(runner_env, tmp_path):  # noqa: F811
    import stat

    w = await world(runner_env, tmp_path)
    rel = await built(w)
    top = Path(tmp_path, review_flow.REVIEWS_DIR)
    top.mkdir()
    os.chmod(top, 0o777)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert error and "not private" in said, said
    top.rmdir()
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert not error, said
    assert stat.S_IMODE(os.stat(top).st_mode) & 0o077 == 0


async def test_a_folder_swapped_for_a_link_after_its_check_is_never_followed(runner_env, tmp_path, monkeypatch):  # noqa: F811
    from nous.api.builtin_tools import _DIR_FD

    if not _DIR_FD:
        pytest.skip("this platform opens no folder by handle")
    w = await world(runner_env, tmp_path)
    rel = await built(w)
    outside = Path(tmp_path.parent, f"{tmp_path.name}-outside")
    outside.mkdir()
    original = review_flow._plain_dir

    def swapped(workspace, parts, *, make):
        at = original(workspace, parts, make=make)
        if make:  # checked: now the goal's folder becomes a link to a folder outside
            goal_dir = Path(workspace, parts[0], parts[1])
            os.rename(goal_dir, outside / "moved")
            os.symlink(outside / "moved", goal_dir, target_is_directory=True)
        return at

    monkeypatch.setattr(review_flow, "_plain_dir", swapped)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[rel])
    assert error and "a link or not a folder" in said, said
    assert not [p for p in outside.rglob("*") if p.is_file()]
    assert await reviews(w) == []


def _frozen_one(tmp_path) -> tuple[uuid.UUID, uuid.UUID, review_flow.Item]:
    """One output frozen into a review's folder, with no database: (goal id, review id, its item)."""
    out = Path(tmp_path, "intentions", "r", "tasks", "1", "out", "a.txt")
    out.parent.mkdir(parents=True)
    out.write_bytes(b"kettle,9.99\n")
    goal_id, review_id = uuid.uuid4(), uuid.uuid4()
    [item] = review_flow.freeze(str(tmp_path), ["intentions/r/tasks/1/out/a.txt"], {("r", "1")}, goal_id, review_id)
    return goal_id, review_id, item


def test_a_tampered_copy_is_never_read(tmp_path):
    from nous.goals import review_runs

    _goal, _review, item = _frozen_one(tmp_path)
    row = (item.name, item.snapshot_path, item.sha256)
    assert review_runs.read_frozen(str(tmp_path), [row]) == {item.name: ["kettle,9.99"]}
    Path(tmp_path, *item.snapshot_path.split("/")).write_bytes(b"kettle,0.01\n")
    with pytest.raises(review_runs.Held, match="changed"):
        review_runs.read_frozen(str(tmp_path), [row])
    copies = {item.name: item.snapshot_path}
    said = review_flow.files_changed(str(tmp_path), [item.name], {("r", "1")}, {item.name: item.sha256}, copies)
    assert said == "the copy of frozen file 1 changed"  # the candidate is stale: its verdict counts for nothing


def test_the_cleanup_never_follows_a_link(tmp_path, monkeypatch):
    from nous.api.builtin_tools import _DIR_FD

    goal_id, review_id, _item = _frozen_one(tmp_path)
    outside = Path(tmp_path.parent, f"{tmp_path.name}-outside")
    outside.mkdir()
    Path(outside, "keep.txt").write_bytes(b"x")
    folder = Path(tmp_path, *review_flow.snapshot_dir(goal_id, review_id).split("/"))
    try:
        os.symlink(outside, folder / "link", target_is_directory=True)
    except OSError:
        pytest.skip("this machine makes no symbolic links")
    review_flow.drop_snapshot(str(tmp_path), goal_id, review_id)  # a link in the folder goes, not what it names
    assert not folder.exists() and Path(outside, "keep.txt").exists()
    if not _DIR_FD:
        return  # shortcut: by path here (Windows), so a swap between the check and the removal is not caught
    goal_id, review_id, _item = _frozen_one(Path(tmp_path, "second"))
    original = review_flow._plain_dir

    def swapped(workspace, parts, *, make):
        at = original(workspace, parts, make=make)
        if not make:  # checked: now the goal's folder becomes a link to the folder outside
            goal_dir = Path(workspace, parts[0], parts[1])
            os.rename(goal_dir, outside / "moved")
            os.symlink(outside, goal_dir, target_is_directory=True)
            Path(outside, parts[2]).mkdir()
            Path(outside, parts[2], "keep.txt").write_bytes(b"x")
        return at

    monkeypatch.setattr(review_flow, "_plain_dir", swapped)
    review_flow.drop_snapshot(str(Path(tmp_path, "second")), goal_id, review_id)
    assert Path(outside, str(review_id), "keep.txt").exists()


# ---- round 3 (Codex, 2026-12-16) ---------------------------------------------------------------------------------


@pytest.mark.parametrize("day", ["same", "next"])
async def test_a_second_session_drops_the_first_sessions_task_on_its_day_only(runner_env, tmp_path, day):  # noqa: F811
    from datetime import date, timedelta

    first_day = date(2026, 12, 14)
    w = await world(runner_env, tmp_path)
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(daily_at_minute=540))
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(sched_date=first_day))
        await s.commit()
    await assign(w)
    await run_state(w, 1, "failed", "errored")
    await next_session(w)
    second_day = first_day if day == "same" else first_day + timedelta(days=1)
    async with w.db.session() as s:
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(sched_date=second_day))
        await s.commit()
    if day == "same":  # this session's own task 1, beside the first session's
        said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="Read more")
        assert not error and said.startswith("Task 1 was given"), said
    rev = (await cycle_of(w)).rev
    said, error = await tools(w, arrival_n=3).task_drop(session=1, task=1, why="The source was down.")
    async with w.db.session() as s:
        dropped = {
            (n, t.n): t.dropped_at is not None
            for n, t in (
                await s.execute(
                    select(GoalSession.n, TeamTask)
                    .join(GoalSession, GoalSession.id == TeamTask.session_id)
                    .where(TeamTask.goal_id == w.goal.id)
                )
            ).all()
        }
    cycle = await cycle_of(w)
    if day == "same":
        assert not error and said.startswith("Task 1 of session 1 is dropped"), said
        assert dropped == {(1, 1): True, (2, 1): False} and cycle.rev == rev + 1
    else:
        assert error and "task 1 of session 1 is not a build task" in said, said
        assert dropped == {(1, 1): False} and (cycle.n, cycle.sched_date, cycle.rev) == (1, first_day, rev)
        assert await drop_lines(w, 1) == 0


async def test_a_held_cycle_drops_nothing(runner_env, tmp_path):  # noqa: F811
    from nous.storage.models import GoalReviewCycle

    w = await world(runner_env, tmp_path)
    await assign(w)
    await run_state(w, 1, "failed", "errored")
    async with w.db.session() as s:
        await s.execute(
            update(GoalReviewCycle)
            .where(GoalReviewCycle.goal_id == w.goal.id)
            .values(state="held", hold_reason="two_failed_reviews")
        )
        await s.commit()
    rev = (await cycle_of(w)).rev
    said, error = await tools(w).task_drop(task=1, why="Not needed.")
    assert error and "held for the owner" in said, said
    async with w.db.session() as s:
        task = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.n == 1))
    assert task.dropped_at is None and (await cycle_of(w)).rev == rev and await drop_lines(w, 1) == 0


def _evidence_row():
    from types import SimpleNamespace

    commits = [{"repo": "me/site", "base": "a" * 40, "head": "b" * 40}]
    return SimpleNamespace(goal_id=uuid.uuid4(), id=uuid.uuid4(), request={"commits": commits})


def _swap_on_mkdir(monkeypatch, workspace: Path, goal_id: uuid.UUID, trap: Path) -> None:
    """When the goal's folder is about to be made, the copies' root (checked already) becomes a link to ``trap``."""
    original = os.mkdir

    def mkdir(path, mode=0o777, *, dir_fd=None):
        top = Path(workspace, review_flow.REVIEWS_DIR)
        if os.path.basename(os.fspath(path)) == str(goal_id) and not top.is_symlink():
            os.rename(top, Path(trap.parent, f"{trap.name}-moved"))
            os.symlink(trap, top, target_is_directory=True)
        return original(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", mkdir)


@pytest.mark.parametrize("writer", ["freeze", "evidence"])
def test_a_root_swapped_while_its_folders_are_made_is_never_followed(tmp_path, monkeypatch, writer):
    from nous.api.builtin_tools import _DIR_FD
    from nous.goals import review_runs

    if not _DIR_FD:
        pytest.skip("this platform opens no folder by handle")
    ws = Path(tmp_path, "ws")
    out = Path(ws, "intentions", "r", "tasks", "1", "out", "a.txt")
    out.parent.mkdir(parents=True)
    out.write_bytes(b"kettle,9.99\n")
    Path(ws, review_flow.REVIEWS_DIR).mkdir(mode=0o700)
    trap = Path(tmp_path, "trap")
    trap.mkdir()
    row = _evidence_row()
    _swap_on_mkdir(monkeypatch, ws, row.goal_id, trap)
    with pytest.raises(review_flow.NotReady, match="a link or not a folder"):
        if writer == "freeze":
            review_flow.freeze(str(ws), ["intentions/r/tasks/1/out/a.txt"], {("r", "1")}, row.goal_id, row.id)
        else:
            review_runs._write_evidence(str(ws), row, ["Commit: found.\n"])
    assert list(trap.iterdir()) == []  # nothing made or written through the link


def test_a_lost_evidence_try_removes_only_its_own_folder(tmp_path):
    from nous.api.builtin_tools import _DIR_FD
    from nous.goals import review_runs

    ws = Path(tmp_path, "ws")
    ws.mkdir()
    row = _evidence_row()
    folder, [item] = review_runs._write_evidence(str(ws), row, ["Commit: found.\n"])
    assert Path(ws, *item.snapshot_path.split("/")).read_bytes() == b"Commit: found.\n"
    kept = review_runs._write_evidence(str(ws), row, ["Commit: found.\n"])[0]  # another try's folder
    review_flow.remove_folder(ws.resolve(), folder)
    assert not folder.exists() and kept.exists()
    if not _DIR_FD:
        return  # shortcut: by path here (Windows), so a swap before the removal is not caught
    trap = Path(tmp_path, "trap")
    Path(trap, kept.name).mkdir(parents=True)
    Path(trap, kept.name, "keep.txt").write_bytes(b"x")
    review = kept.parent
    os.rename(review, Path(tmp_path, "moved"))
    os.symlink(trap, review, target_is_directory=True)  # the review's folder, checked by the caller, now a link
    review_flow.remove_folder(ws.resolve(), kept)
    assert Path(trap, kept.name, "keep.txt").exists()
