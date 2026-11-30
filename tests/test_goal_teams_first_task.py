"""The first task of a team's session plans it: the main model, one file tool, and words that ask for the split. The
first task of any other goal, and its decision turns' block, are byte for byte as before."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import active, first_result, reset_goal_report_channel, started  # noqa: F401
from team_support import team_session, team_world
from test_goal_teams_carrier import DROP

from nous import worker_options
from nous.api.execution_context import ExecutionContext
from nous.config import Settings
from nous.goals import charter
from nous.handlers.subtask_executor import execute_hardened
from nous.heart.result_memory import classify_for_memory

GOAL = SimpleNamespace(
    short_id=7,
    title="Tidy the notes",
    objective="Merge the duplicate notes",
    done_when="No two notes say the same thing",
    total_budget=2_000_000,
    day_budget=500_000,
    deadline_at=None,
)


async def first_task(w, root):
    return await w.env.heart.subtasks.get(uuid.UUID(root.source_id))


@pytest.mark.postgres_only
async def test_the_first_task_of_a_team_runs_on_the_main_model_and_may_only_read_files(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    task = await first_task(w, root)
    assert task.model == w.env.settings.model != w.env.settings.background_model
    assert task.metadata_["worker"] == {"tools": ["read_file"]} and task.metadata_["team_session"] is True
    context = ExecutionContext.for_subtask(task, "subtask-1")
    assert context.worker_tools == frozenset({"read_file"}) and context.writes_no_memory is True
    assert worker_options.sends_out(context.worker_tools) is False
    assert context.root_intention_id == root.id and context.coordinator is False
    assert charter.TEAM_CLOSING in task.task and charter.CLOSING not in task.task


@pytest.mark.postgres_only
async def test_the_first_task_of_another_goal_is_as_before(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    root, _row = await started(w, await active(w))
    task = await first_task(w, root)
    assert task.model == w.env.settings.background_model
    assert set(task.metadata_) == {"goal_id", "goal_session", "intention"}
    assert charter.CLOSING in task.task and charter.TEAM_CLOSING not in task.task
    assert ExecutionContext.for_subtask(task, "subtask-1").writes_no_memory is False


@pytest.mark.postgres_only
async def test_in_its_run_it_is_offered_the_file_tool_and_its_report(runner_env):  # noqa: F811
    report = use("submit_final_report", summary="Split: one member reads, one checks. " * 3, confidence=0.8)
    w = await team_world(runner_env, [use("list_tasks")], [report])

    async def read_file(**_kw):
        return {"content": [{"type": "text", "text": "notes"}]}

    w.env.dispatcher.register("read_file", read_file, {"type": "object", "properties": {}, "description": "d"})
    _goal, root, _row = await team_session(w)
    task = await first_task(w, root)
    _text, result = await execute_hardened(
        task, "subtask-first", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings
    )
    assert result.ok
    assert {tool["name"] for tool in w.model.calls[0]["tools"]} == {"read_file", "submit_final_report"}
    [refused] = w.model.calls[1]["messages"][-1]["content"]
    assert refused["is_error"] and "not available in this task" in refused["content"]


@pytest.mark.postgres_only
async def test_it_is_not_run_while_roles_and_tool_lists_are_off(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    w.env.settings._worker_options_mode = "off"
    _text, result = await execute_hardened(
        await first_task(w, root), "subtask-first", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings
    )
    assert not result.ok and w.model.calls == []


def test_its_result_is_not_stored_as_an_episode():
    settings = Settings(_env_file=None, result_memory_enabled=True)
    row = SimpleNamespace(
        status="completed",
        result="The split. " * 60,
        error=None,
        task="t",
        metadata_={"team_session": True},
        dag_node_id=None,
        parent_channel="telegram:1",
        parent_session_id="s",
        notify=False,
        worker_id="w",
        final_outcome="completed",
    )
    assert classify_for_memory(row, settings).reason == "team"


@pytest.mark.postgres_only
async def test_the_goal_block_of_a_coordinators_turn_says_so_and_another_goals_does_not(runner_env):  # noqa: F811
    w = await team_world(runner_env, [DROP], [DROP])
    _goal, root, _row = await team_session(w)
    plain, _row = await started(w, await active(w, title="No team"))
    for r in (root, plain):
        await first_result(w, r)
        await w.cont.run_arrival(r.id)
    prompts = [str(call["messages"][0]["content"]) for call in w.model.calls]
    assert charter.TEAM_LINE in prompts[0] and charter.TEAM_LINE not in prompts[1]


# ---- the words ---------------------------------------------------------------------------------------------------


def test_without_a_team_the_texts_are_byte_identical():
    task = {"plan": [], "journal_rows": [], "spent": 0, "day_spent": 0}
    assert charter.session_task(GOAL, **task, team=False) == charter.session_task(GOAL, **task)
    block = {**task, "session_n": 1, "session_ended": False, "citeable": []}
    assert charter.goal_block(GOAL, **block, team=False) == charter.goal_block(GOAL, **block)


def test_with_a_team_only_the_closing_words_and_one_line_differ():
    task = {"plan": [], "journal_rows": [], "spent": 0, "day_spent": 0}
    plain, team = charter.session_task(GOAL, **task).text, charter.session_task(GOAL, **task, team=True).text
    assert team == plain.replace(charter.CLOSING, charter.TEAM_CLOSING) != plain
    block = {**task, "session_n": 1, "session_ended": False, "citeable": []}
    plain, team = charter.goal_block(GOAL, **block).text, charter.goal_block(GOAL, **block, team=True).text
    assert team.replace(f"\n{charter.TEAM_LINE}", "", 1) == plain != team
