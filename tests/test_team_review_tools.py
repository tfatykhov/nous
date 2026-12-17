"""The review's roles work as members do (owner, 2026-12-17): a member's tools that neither read private things nor
reach out, a sandbox member's rounds, calls and time, and their tool results never pruned."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from team_support import team_world
from test_team_review_runs import TOOLS, ready, turns

from nous import team_task, worker_options
from nous.api.execution_context import ExecutionContext
from nous.api.tool_classes import BOX_TOOLS
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.goals import review_runs
from nous.goals.team_tools import side_of
from nous.goals.team_work import task_loader
from nous.handlers.subtask_executor import execute_hardened
from nous.storage.models import Subtask


def test_the_roles_get_a_members_tools_that_read_nothing_private_and_send_nothing_out():
    assert review_runs.TOOLS == TOOLS == worker_options.resolve_tools(list(TOOLS), {}, box=True)
    assert set(TOOLS) <= worker_options.TEAM_TOOLS and side_of(TOOLS) == "neither"
    assert BOX_TOOLS.isdisjoint(TOOLS)  # box_run can push and merge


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


@pytest.mark.postgres_only
@pytest.mark.parametrize("review", [True, False])
async def test_a_review_runs_tool_results_are_never_pruned(runner_env, review):  # noqa: F811
    from nous.api.compaction import ConversationCompactor

    report = {"type": "object", "properties": {}, "description": "d"}

    async def done(**_kw):
        return "ok", False

    w = await team_world(runner_env, [use("list_tasks")], [use("submit_final_report")])
    runner = w.env.runner
    runner._compactor = ConversationCompactor(w.env.settings)
    pruned = []
    runner._compactor.prune_tool_results = lambda messages: pruned.append(len(messages)) or []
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
    assert (pruned == []) is review, pruned
