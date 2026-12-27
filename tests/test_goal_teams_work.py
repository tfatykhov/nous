"""The tasks of a team's session: how each stands is read from its run's row, a run is checked against its record, and a
run a restart cut off is queued again once and failed after that."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from f099_support import env_factory, inbox_rows, make_child, runner_env, use  # noqa: F401
from goals_support import active, reset_goal_report_channel, started  # noqa: F401
from sqlalchemy import select, update
from team_support import team_session, team_task, team_world

from nous import main, worker_options
from nous import team_task as team_task_module
from nous.goals import team_work
from nous.goals.driver import GoalDriver
from nous.goals.team_work import LostRuns, TaskView, requeue_team_runs, task_loader, task_text, tasks_of
from nous.handlers.subtask_executor import execute_hardened
from nous.handlers.subtask_worker import SubtaskWorkerPool
from nous.judge.brief_judge import text_hash
from nous.storage.models import Subtask, TeamMessage, TeamTask

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
MODEL = "claude-x"
REPORT = use("submit_final_report", summary="The team plan costs 12 units per seat and month. " * 2, confidence=0.8)


# ---- states and numbers --------------------------------------------------------------------------------------------


def view(
    status=None, outcome=None, *, lost=0, attempts=0, age=0, run=True, waits=False, extended_to=None, **over
) -> TaskView:
    task = SimpleNamespace(
        run_id=uuid.uuid4() if run else None, token_cap=1000, extended_to=extended_to,
        lost_runs=lost, not_started="waiting" if waits else None,
    )
    if status is None:
        return TaskView(task, None)
    row = {
        "status": status,
        "final_outcome": outcome,
        "attempts": attempts,
        "tokens_in": 70,
        "tokens_out": 5,
        "started_at": NOW - timedelta(seconds=age),
        "timeout_seconds": 600,
        **over,
    }
    return TaskView(task, SimpleNamespace(**row))


@pytest.mark.parametrize(
    ("shown", "state", "is_open"),
    [
        (view(run=False), "not started", False),
        (view(), "failed", False),  # its run's row is gone
        (view("pending"), "queued", True),
        (view("running"), "working", True),
        (view("completed", "completed"), "done", False),
        (view("completed", "incomplete_blocked"), "could not finish", False),
        (view("failed", "incomplete_blocked"), "could not finish", False),
        (view("completed", "incomplete_no_terminal"), "failed", False),
        (view("completed", None), "failed", False),
        (view("failed", "timed_out"), "failed", False),
        (view("cancelled", "cancelled"), "cancelled", False),
    ],
)
def test_the_state_of_a_task_is_its_runs(shown, state, is_open):
    assert (shown.state, shown.open) == (state, is_open)


@pytest.mark.parametrize(
    ("shown", "reserved"),
    [
        (view(run=False), 0),
        (view(run=False, waits=True), 1000),  # a waiting task holds its full cap
        (view("pending"), 1000),
        (view("running"), 1000),
        (view("completed", "completed", attempts=1), 0),
        (view("failed", "errored", attempts=1), 0),
        (view("cancelled", attempts=0, age=600), 1000),  # it may still report
        (view("cancelled", attempts=0, age=899), 1000),
        (view("cancelled", age=899, extended_to=1500), 1500),
        (view("cancelled", age=901, extended_to=1500), 0),
        (view("cancelled", attempts=0, age=901), 0),
        (view("cancelled", attempts=1, age=10), 0),  # it has reported
        (view("cancelled", attempts=0, started_at=None), 0),  # it never ran
        (view("running", lost=1), 2000),
        (view("running", lost=1, extended_to=1500), 3000),
        (view("failed", "errored", lost=2, extended_to=1500), 3000),
        (view("failed", "errored", attempts=1, lost=2), 2000),
    ],
)
def test_the_tokens_held_back_for_a_task_go_with_its_runs_state(shown, reserved):
    assert shown.reserved(NOW) == reserved


def test_resumed_task_keeps_the_prior_interrupted_allowance():
    resumed = view("running", lost=1)
    resumed.run.metadata_ = {"interrupted_cap": 1500}
    assert resumed.reserved(NOW) == 2500


def test_what_a_run_spent_is_known_once_it_reported():
    assert view("completed", attempts=1).spent == 75
    assert view("running").spent is None and view(run=False).spent is None


# ---- rows ----------------------------------------------------------------------------------------------------------


async def run_row(w, root, *, status="running", tools=("list_tasks",), n=1, age=0, **over) -> tuple[Subtask, TeamTask]:
    """A run of a task of ``root``'s session and the task's row, as an assignment writes them."""
    child = await make_child(w.env, root)
    run_id, task_id = uuid.UUID(child.source_id), uuid.uuid4()
    goal, row = w.goal, w.row
    texts = {"member": "Researcher 1", "title": "Read", "brief": "Read about Tool A", "done_when": "the price is known"}
    digest = text_hash(
        goal_title=goal.title,
        goal_done_when=goal.done_when,
        tools=tools,
        role_id=None,
        role_version=None,
        model=MODEL,
        input_digests=(),
        **texts,
    )
    task = team_task(
        w, goal, row, run_id, n, id=task_id, tools=list(tools), model=MODEL, text_hash=digest, **{**texts, **over}
    )
    stamp = team_task_module.build_stamp(team_task_module.TeamTask(task_id, root.id, n, task.token_cap))
    async with w.db.session() as s:
        sub = await s.get(Subtask, run_id)
        sub.task, sub.model = task_text(**texts), MODEL
        sub.metadata_ = {**sub.metadata_, **worker_options.build_stamp(None, tools), **stamp, "max_attempts": 1}
        sub.status, sub.worker_id = status, "worker-0" if status == "running" else None
        sub.started_at = datetime.now(UTC) - timedelta(seconds=age) if status == "running" else None
        sub.timeout_seconds = 600
        s.add(task)
        await s.commit()
    return await w.env.heart.subtasks.get(run_id), task


async def world(runner_env, *steps, **settings):  # noqa: F811
    w = await team_world(runner_env, *steps, **settings)
    w.goal, w.root, w.row = await team_session(w)
    return w


async def row_of(w, run) -> Subtask:
    return await w.env.heart.subtasks.get(run.id)


async def lost_of(w, task) -> int:
    async with w.db.session() as s:
        return await s.scalar(select(TeamTask.lost_runs).where(TeamTask.id == task.id))


def settle(w, *, alive=(), at_start):
    return requeue_team_runs(w.db, w.agent, w.env.settings, w.env.heart, alive=alive, at_start=at_start)


@pytest.mark.postgres_only
async def test_the_tasks_of_a_session_come_with_their_runs_and_no_other_sessions_do(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, task = await run_row(w, w.root, n=2)
    async with w.db.session() as s:
        s.add(team_task(w, w.goal, w.row, None, 1, not_started="found"))
        await s.commit()
        views = await tasks_of(s, w.agent, w.row.id)
        assert [(v.task.n, v.state) for v in views] == [(1, "not started"), (2, "working")]
        assert views[1].run.id == run.id and views[1].task.id == task.id
        assert await tasks_of(s, "another-agent", w.row.id) == []
        assert await tasks_of(s, w.agent, uuid.uuid4()) == []


# ---- the record ----------------------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_a_run_is_the_one_that_was_checked_and_runs(runner_env):  # noqa: F811
    w = await world(runner_env, [REPORT])
    run, task = await run_row(w, w.root)
    team_task_module.set_task_loader(task_loader(w.db, w.agent))
    try:
        record = await task_loader(w.db, w.agent)(task.id)
        assert record.run_id == run.id and record.task_text == run.task
        _text, result = await execute_hardened(
            run, "subtask-1", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings
        )
        assert result.ok and len(w.model.calls) == 1
    finally:
        team_task_module.set_task_loader(None)


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["brief", "title", "done_when", "member", "tools", "model", "token_cap", "row text"])
async def test_a_run_whose_record_or_row_changed_makes_no_call(runner_env, change):  # noqa: F811
    w = await world(runner_env)
    run, task = await run_row(w, w.root)
    async with w.db.session() as s:
        if change == "row text":
            await s.execute(update(Subtask).where(Subtask.id == run.id).values(task=run.task + " and more"))
        else:
            new = {"tools": ["read_file"], "token_cap": 7}.get(change, "something else")
            await s.execute(update(TeamTask).where(TeamTask.id == task.id).values({change: new}))
        await s.commit()
    team_task_module.set_task_loader(task_loader(w.db, w.agent))
    try:
        _text, result = await execute_hardened(
            await row_of(w, run), "subtask-1", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings
        )
    finally:
        team_task_module.set_task_loader(None)
    assert not result.ok and w.model.calls == []
    assert team_task_module.CHANGED in ((await row_of(w, run)).error or "")


@pytest.mark.postgres_only
async def test_the_loader_reads_its_agents_tasks_that_have_a_run(runner_env):  # noqa: F811
    w = await world(runner_env)
    _run, task = await run_row(w, w.root)
    not_started = team_task(w, w.goal, w.row, None, 2, id=uuid.uuid4(), not_started="found")
    async with w.db.session() as s:
        s.add(not_started)
        await s.commit()
    assert await task_loader(w.db, w.agent)(not_started.id) is None
    assert await task_loader(w.db, "another-agent")(task.id) is None
    assert await task_loader(w.db, w.agent)(uuid.uuid4()) is None


async def test_the_read_of_a_record_has_a_time_limit(monkeypatch):
    monkeypatch.setattr(team_work, "RECORD_SECONDS", 0.05)

    class Slow:
        def session(self):
            return self

        async def __aenter__(self):
            await asyncio.sleep(30)

        async def __aexit__(self, *exc):
            return None

    with pytest.raises(TimeoutError):
        await task_loader(Slow(), "a")(uuid.uuid4())


def test_the_frame_holds_the_checked_texts_and_no_text_of_the_goal():
    text = task_text(member="M 1", title="T", brief="B", done_when="D")
    assert text.startswith("You are M 1, a member of a team. Your task: T\n\nB\n\nIt is done when: D\n")


# ---- the runs a restart cut off -------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_a_run_cut_off_is_queued_again_once_as_the_same_row_and_then_failed(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, task = await run_row(w, w.root)
    assert await settle(w, at_start=True) == 1
    row = await row_of(w, run)
    assert (row.id, row.status, row.worker_id, row.started_at) == (run.id, "pending", None, None)
    assert await lost_of(w, task) == 1
    async with w.db.session() as s:
        assert len(await tasks_of(s, w.agent, w.row.id)) == 1
        await s.execute(
            update(Subtask).where(Subtask.id == run.id).values(status="running", started_at=datetime.now(UTC))
        )
        await s.commit()
    assert await settle(w, at_start=True) == 1
    row = await row_of(w, run)
    assert (row.status, row.final_outcome, row.error) == ("failed", "errored", "stopped by a restart")
    assert row.completed_at is not None and await lost_of(w, task) == 2
    async with w.db.session() as s:
        [shown] = await tasks_of(s, w.agent, w.row.id)
    assert (shown.spent, shown.reserved(datetime.now(UTC))) == (None, 2 * task.token_cap)
    [told] = await inbox_rows(w.env, run.id)  # the coordinator hears of it
    assert "stopped by a restart" in told.body
    assert await settle(w, at_start=True) == 0


@pytest.mark.postgres_only
@pytest.mark.parametrize("listed", [(MODEL,), ("claude-opus-5-5",)])
async def test_a_run_queued_again_keeps_its_model_whatever_the_list_says_now(runner_env, listed):  # noqa: F811
    w = await world(runner_env)
    run, task = await run_row(w, w.root, difficulty="hard", model_source="difficulty", model_policy=1)
    w.env.settings._worker_models = listed  # the second: its model was taken off the list since it was made
    assert await settle(w, at_start=True) == 1
    row = await row_of(w, run)
    assert (row.id, row.status, row.model) == (run.id, "pending", MODEL)  # no other model is picked
    async with w.db.session() as s:
        assert (await s.get(TeamTask, task.id)).model == MODEL


@pytest.mark.postgres_only
@pytest.mark.parametrize("tools", [("browser_task",), ("list_tasks", "send_email"), ("nobody_classified_this",)])
async def test_a_run_that_could_act_outside_is_not_run_again(runner_env, tools):  # noqa: F811
    w = await world(runner_env)
    run, task = await run_row(w, w.root, tools=tools)
    assert await settle(w, at_start=True) == 1
    assert (await row_of(w, run)).status == "failed" and await lost_of(w, task) == 1


@pytest.mark.postgres_only
async def test_a_stamped_run_with_no_task_is_failed(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, task = await run_row(w, w.root)
    async with w.db.session() as s:
        await s.delete(await s.get(TeamTask, task.id))
        await s.commit()
    assert await settle(w, at_start=True) == 1 and (await row_of(w, run)).status == "failed"


@pytest.mark.postgres_only
async def test_a_run_that_ended_meanwhile_is_left_as_it_ended(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, task = await run_row(w, w.root)
    await w.env.heart.subtasks.complete(run.id, "found it", final_outcome="completed")
    assert await team_work._settle(w.db, w.agent, run.id) is None
    assert (await row_of(w, run)).status == "completed" and await lost_of(w, task) == 0


@pytest.mark.postgres_only
async def test_a_teams_run_is_not_among_the_stale_ones(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, _task = await run_row(w, w.root, tools=("browser_task",), age=10_000)
    plain = uuid.UUID((await make_child(w.env, w.root)).source_id)
    no_metadata = (await w.env.heart.subtasks.create("other work")).id
    async with w.db.session() as s:
        old = {"status": "running", "started_at": datetime(2026, 1, 1, tzinfo=UTC)}
        await s.execute(update(Subtask).where(Subtask.id.in_([plain, no_metadata])).values(**old))
        await s.execute(update(Subtask).where(Subtask.id == no_metadata).values(metadata_=None))
        await s.commit()
    assert await w.env.heart.subtasks.reclaim_stale() == 2
    assert (await row_of(w, run)).status == "running"


@pytest.mark.postgres_only
async def test_other_rows_are_left_alone(runner_env):  # noqa: F811
    w = await world(runner_env)
    queued, _task = await run_row(w, w.root, status="pending")
    plain = uuid.UUID((await make_child(w.env, w.root)).source_id)
    async with w.db.session() as s:
        await s.execute(
            update(Subtask).where(Subtask.id == plain).values(status="running", started_at=datetime(2026, 1, 1))
        )
        await s.commit()
    assert await settle(w, at_start=True) == 0
    assert (await row_of(w, queued)).status == "pending"
    assert (await w.env.heart.subtasks.get(plain)).status == "running"
    assert await requeue_team_runs(w.db, "another-agent", w.env.settings, w.env.heart, alive=(), at_start=True) == 0


@pytest.mark.postgres_only
async def test_later_only_a_run_past_its_time_that_no_worker_has_is_settled(runner_env):  # noqa: F811
    w = await world(runner_env)
    young, _a = await run_row(w, w.root, n=1, age=600)  # its limit is 600 s; the grace is not over
    had, _b = await run_row(w, w.root, n=2, age=700)
    gone, _c = await run_row(w, w.root, n=3, age=700)
    assert await settle(w, alive={had.id}, at_start=False) == 1
    assert [(await row_of(w, r)).status for r in (young, had, gone)] == ["running", "running", "pending"]


@pytest.mark.postgres_only
async def test_one_row_that_cannot_be_settled_does_not_stop_the_next(runner_env, monkeypatch):  # noqa: F811
    w = await world(runner_env)
    first, _a = await run_row(w, w.root, n=1)
    second, _b = await run_row(w, w.root, n=2)
    real = team_work._settle

    async def sometimes(database, agent_id, run_id):
        if run_id == first.id:
            raise RuntimeError("no database")
        return await real(database, agent_id, run_id)

    monkeypatch.setattr(team_work, "_settle", sometimes)
    assert await settle(w, at_start=True) == 1
    assert (await row_of(w, first)).status == "running" and (await row_of(w, second)).status == "pending"


@pytest.mark.postgres_only
async def test_no_running_row_is_left_when_the_stuck_chains_are_looked_for(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, _task = await run_row(w, w.root, age=10_000)
    w.driver.lost_runs = LostRuns(w.db, w.agent, w.env.settings, w.env.heart)
    w.driver.lost_runs.alive = lambda: set()
    seen = []
    real = w.driver.catch_stuck

    async def catch_stuck():
        seen.append((await row_of(w, run)).status)
        return await real()

    w.driver.catch_stuck = catch_stuck
    report = await w.driver.tick()
    assert seen == ["pending"] and report.stopped == 0


@pytest.mark.postgres_only
async def test_a_failure_to_settle_does_not_end_the_tick(runner_env):  # noqa: F811
    w = await world(runner_env)
    failing = AsyncMock(side_effect=RuntimeError("no database"))
    w.driver.lost_runs = SimpleNamespace(later=failing, clear_quotes=failing)
    assert (await w.driver.tick()).stopped == 0 and failing.await_count == 2
    w.driver.lost_runs = None
    assert (await w.driver.tick()).stopped == 0


@pytest.mark.postgres_only
async def test_nothing_is_looked_for_later_while_the_workers_are_not_known(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, _task = await run_row(w, w.root, age=10_000)
    await LostRuns(w.db, w.agent, w.env.settings, w.env.heart).later()
    assert (await row_of(w, run)).status == "running"


# ---- the quotes of checks -------------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_what_a_check_quoted_is_cleared_after_fourteen_days_and_its_row_stays(runner_env):  # noqa: F811
    w = await world(runner_env)

    def line(key, *, days, kind="check", agent=None):
        return TeamMessage(
            agent_id=agent or w.agent,
            goal_id=w.goal.id,
            session_id=w.row.id,
            at=datetime.now(UTC) - timedelta(days=days),
            sender="Check",
            recipient="Coordinator",
            kind=kind,
            body="quoted",
            source_key=key,
        )

    other = f"other-{uuid.uuid4().hex[:8]}"
    async with w.db.session() as s:
        s.add_all(
            [line("a", days=15), line("b", days=13), line("c", days=15, kind="note"), line("d", days=15, agent=other)]
        )
        await s.commit()
    lost = LostRuns(w.db, w.agent, w.env.settings, w.env.heart)
    await lost.clear_quotes()
    async with w.db.session() as s:
        rows = (await s.execute(select(TeamMessage).where(TeamMessage.goal_id == w.goal.id))).scalars()
        left = {row.source_key: (row.body, row.body_cleared_at is not None) for row in rows}
    assert left == {"a": ("", True), "b": ("quoted", False), "c": ("quoted", False), "d": ("quoted", False)}
    assert await team_work.clear_quotes(w.db, w.agent) == 0  # done once
    calls = AsyncMock()
    lost._args = (SimpleNamespace(session=calls), w.agent, None, None)
    await lost.clear_quotes()  # not again within the hour
    assert calls.call_count == 0


# ---- the workers' start --------------------------------------------------------------------------------------------


async def test_the_workers_start_settles_them_first_and_starts_in_any_case():
    order = []

    def step(name, value=0):
        async def call():
            order.append(name)
            return value

        return call

    async def fails():
        order.append("settled")
        raise RuntimeError("no database")

    subtasks = SimpleNamespace(cancel_orphaned_inline=step("inline"), reclaim_stale=step("stale"))
    settings = SimpleNamespace(subtask_workers=0, subtask_poll_interval=1.0)
    pool = SubtaskWorkerPool(runner=None, heart=SimpleNamespace(subtasks=subtasks), settings=settings)
    await pool.start()
    assert order == ["inline", "stale"]
    order.clear()
    pool.before_start = fails
    await pool.start()
    assert order == ["settled", "inline", "stale"]
    assert pool.in_flight() == set()
    pool._inflight_state = {1: None}
    assert pool.in_flight() == {1}


@pytest.mark.postgres_only
async def test_the_goals_wiring_binds_the_record_and_the_lost_runs(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    w.env.settings.goals_enabled = True
    unbound = dict.fromkeys(("set_goal_turns", "set_team_start", "set_goals"), lambda _fn: None)
    runner = SimpleNamespace(**unbound, wake=lambda: None)
    try:
        driver = main._build_goals(w.env.settings, database=w.db, heart=w.env.heart, continuation_runner=runner)
        assert isinstance(driver, GoalDriver) and isinstance(driver.lost_runs, LostRuns)
        assert team_task_module._task_loader is not None
    finally:
        team_task_module.set_task_loader(None)


def test_the_start_and_the_shutdown_are_wired_in_order():
    source = main.__loader__.get_source(main.__name__)
    bound = source.index("subtask_pool.before_start = goal_driver.lost_runs.at_start")
    assert source.index("goal_driver = _build_goals(") < bound < source.index("await subtask_pool.start()")
    assert source.index("goal_driver.lost_runs.alive = subtask_pool.in_flight") > bound
    assert "team_task.set_task_loader(None)" in source
