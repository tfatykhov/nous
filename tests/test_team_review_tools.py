"""The review's roles work as members do (owner, 2026-12-17): a member's tools that neither read private things nor
reach out nor write, a sandbox member's rounds, calls and time, their tool results never pruned or compressed, and a
stop with a hold before their history overflows the model's context."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import update
from team_support import team_world
from test_team_review_ready import reviews
from test_team_review_runs import TOOLS, answer, cycle_now, ready, step, turns

from nous import team_task, worker_options
from nous.api.execution_context import ExecutionContext
from nous.api.tool_classes import BOX_TOOLS
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.goals import review_runs
from nous.goals.team_tools import side_of
from nous.goals.team_work import task_loader
from nous.handlers.subtask_executor import execute_hardened
from nous.storage.models import GoalReview, Subtask, TeamTask


def test_the_roles_get_a_members_tools_that_read_nothing_private_and_send_nothing_out():
    assert review_runs.TOOLS == TOOLS == worker_options.resolve_tools(list(TOOLS), {}, box=True)
    assert set(TOOLS) <= worker_options.TEAM_TOOLS and side_of(TOOLS) == "neither"
    assert BOX_TOOLS.isdisjoint(TOOLS)  # box_run can push and merge
    assert not {"write_file", "cache_retrieve"} & set(TOOLS)  # a shared private folder; no original is cached


@pytest.mark.postgres_only
async def test_a_review_run_gets_a_sandbox_members_rounds_and_calls(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [turn] = await turns(w)
    async with w.db.session() as s:
        run = await s.get(Subtask, turn.run_id)
    assert run.timeout_seconds == team_task.BOX_SECONDS == 3600
    seen = []

    async def run_turn(**kwargs):
        seen.append((kwargs["max_tool_calls"], kwargs.get("max_rounds"), kwargs["context"].review))
        raise RuntimeError("the call is all this test needs")

    monkeypatch.setattr(w.env.runner, "run_turn", run_turn)
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        await execute_hardened(run, "subtask-review", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings)
    finally:
        team_task.set_task_loader(None)
    assert seen[0] == (team_task.BOX_CALLS, team_task.BOX_ROUNDS, True) == (80, 60, True)


def test_a_review_run_stops_before_its_next_call_would_not_leave_room_for_its_reply():
    window, reply = 200_000, 4_096
    room = window - reply - team_task.REVIEW_CONTEXT_MARGIN
    team_task.review_room(room - 1_000, 3_000, window, reply)  # 1,000 new tokens fit exactly
    with pytest.raises(team_task.ReviewContextFull, match="200,000"):
        team_task.review_room(room - 1_000, 3_003, window, reply)


async def _a_turn(runner_env, monkeypatch, review: bool, **settings):  # noqa: F811
    """One run of two model calls (a list_tasks call, then the report) with ``review`` on its context: how often the
    tool results were pruned and compressed."""
    from nous.api import runner as runner_module
    from nous.api.compaction import ConversationCompactor

    report = {"type": "object", "properties": {}, "description": "d"}

    async def done(**_kw):
        return "ok", False

    w = await team_world(runner_env, [use("list_tasks")], [use("submit_final_report")])
    for key, value in settings.items():
        setattr(w.env.settings, key, value)
    runner = w.env.runner
    runner._compactor = ConversationCompactor(w.env.settings)
    pruned, compressed = [], []
    runner._compactor.prune_tool_results = lambda messages: pruned.append(len(messages)) or []
    real = runner_module.smart_compress

    async def smart_compress(*args, **kwargs):
        compressed.append(args[0])
        return await real(*args, **kwargs)

    monkeypatch.setattr(runner_module, "smart_compress", smart_compress)
    runner._heart = SimpleNamespace(
        learn=AsyncMock(), db=w.db, subtasks=SimpleNamespace(mark_team_private_read=AsyncMock())
    )
    root = uuid.uuid4()
    context = ExecutionContext(
        kind="subtask",
        subtask_id=uuid.uuid4(),
        team_task=team_task.TeamTask(uuid.uuid4(), root, 1, 1000),
        review=review,
        authority=AUTHORITY_INTERNAL,
        intention_id=root,
        root_intention_id=root,
    )
    await runner.run_turn(
        f"s-{review}",
        "go",
        is_background=True,
        skip_episode=True,
        extra_tools={"submit_final_report": ({"name": "submit_final_report", "input_schema": report}, done)},
        context=context,
    )
    return pruned, compressed


@pytest.mark.postgres_only
@pytest.mark.parametrize("review", [True, False])
async def test_a_review_runs_tool_results_are_never_pruned_or_compressed(runner_env, monkeypatch, review):  # noqa: F811
    pruned, compressed = await _a_turn(runner_env, monkeypatch, review)
    assert (pruned == [], compressed == []) == (review, review), (pruned, compressed)


@pytest.mark.postgres_only
async def test_a_review_run_with_no_room_left_stops_before_its_next_call(runner_env, monkeypatch):  # noqa: F811
    with pytest.raises(team_task.ReviewContextFull):
        await _a_turn(runner_env, monkeypatch, True, context_window=20_000)  # less than a reply and the margin
    await _a_turn(runner_env, monkeypatch, False, context_window=20_000)  # any other run: as before


async def _out_of_context(w, monkeypatch, served: list) -> str | None:  # noqa: F811
    """The running role's run reads ``served`` ([name, start, end]), runs out of context; then one step."""
    running = next(t for t in await turns(w) if t.state == "running")
    [row] = (await reviews(w))[-1:]
    async with w.db.session() as s:
        record = {**row.request, "served": {**row.request.get("served", {}), str(running.task_id): served}}
        await s.execute(update(GoalReview).where(GoalReview.id == row.id).values(request=record))
        await s.commit()
        run = await s.get(Subtask, running.run_id)

    async def run_turn(**_kwargs):
        raise team_task.ReviewContextFull("the run's history needs about 990,000 tokens")

    monkeypatch.setattr(w.env.runner, "run_turn", run_turn)
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        await execute_hardened(run, "subtask-review", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings)
    finally:
        team_task.set_task_loader(None)
    return await step(w)


@pytest.mark.postgres_only
async def test_a_role_run_out_of_context_that_read_more_is_continued_not_failed(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    assert await _out_of_context(w, monkeypatch, [[w.rel, 0, 100]]) == "started the reviewer, exchange 1"
    [first, second] = await turns(w)
    assert (first.state, second.attempt, second.state) == ("failed", 2, "running")
    assert first.block.startswith(review_runs.CONTINUED + "the reviewer's run ran out of the model's context")
    assert "ran out of the model's context; what it read counts" in (await task_of(w, second)).brief
    # It read on past the first run: continued again. A continuation is not a failed try, so the retry is still there.
    assert await _out_of_context(w, monkeypatch, [[w.rel, 50, 200]]) == "started the reviewer, exchange 1"
    assert await answer(w, None) == "started the reviewer, exchange 1"  # malformed: retried once
    assert [(t.attempt, t.state) for t in await turns(w)] == [
        (1, "failed"),
        (2, "failed"),
        (3, "failed"),
        (4, "running"),
    ]


@pytest.mark.postgres_only
async def test_a_role_run_out_of_context_that_read_nothing_new_holds_the_review(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    assert await _out_of_context(w, monkeypatch, [[w.rel, 0, 100]]) == "started the reviewer, exchange 1"
    assert await _out_of_context(w, monkeypatch, [[w.rel, 10, 90]]) == "held: reviewer_unavailable"  # it would loop
    assert (await cycle_now(w)).hold_reason == "reviewer_unavailable"
    assert [(t.state, t.block) for t in await turns(w)][1] == (
        "failed",
        "the reviewer's run ran out of the model's context: the run's history needs about 990,000 tokens",
    )


@pytest.mark.postgres_only
async def test_continuations_end_at_the_reviews_role_runs(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    for n in range(1, review_runs.ROLE_RUNS_MAX):
        assert await _out_of_context(w, monkeypatch, [[w.rel, 0, n]]) == "started the reviewer, exchange 1"
    assert await _out_of_context(w, monkeypatch, [[w.rel, 0, 99]]) == "held: reviewer_unavailable"
    assert len(await turns(w)) == review_runs.ROLE_RUNS_MAX


def test_read_more_counts_only_characters_no_other_run_of_the_role_was_served():
    run = lambda n, role="reviewer": SimpleNamespace(task_id=n, role=role)  # noqa: E731
    row = SimpleNamespace(
        request={
            "served": {
                "1": [["a", 0, 50], ["a", 50, 100]],
                "2": [["a", 0, 100]],
                "3": [["a", 90, 101]],
                "4": [["b", 0, 1]],
                "5": [["a", 0, 300]],
            }
        }
    )
    assert not review_runs.read_more(row, [run(1), run(2)], run(2))  # adjacent spans join
    assert review_runs.read_more(row, [run(1), run(3)], run(3))  # one character past
    assert review_runs.read_more(row, [run(1), run(4)], run(4))  # another file
    assert review_runs.read_more(row, [run(5, "critic"), run(2)], run(2))  # the critic's reading is not the reviewer's
    assert not review_runs.read_more(row, [run(1), run(6)], run(6))  # nothing served


async def task_of(w, turn) -> TeamTask:
    async with w.db.session() as s:
        return await s.get(TeamTask, turn.task_id)
