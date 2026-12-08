"""The first task of a team's session plans it: the main model, one file tool, and words that ask for the split. The
first task of any other goal, and its decision turns' block, are byte for byte as before."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import active, first_result, reset_goal_report_channel, started  # noqa: F401
from team_support import team_session, team_world
from test_goal_teams_carrier import DROP
from test_goal_tool_grants_boot import GRANTS

from nous import worker_options
from nous.api.execution_context import ExecutionContext
from nous.autonomy import tool_guard
from nous.autonomy.tool_guard import ToolGuard
from nous.config import Settings
from nous.goals import charter, evidence
from nous.goals.grants import GoalToolGrants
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
@pytest.mark.parametrize("team", [True, False])
async def test_it_is_told_who_uses_an_allowed_tool_and_of_no_message_of_its_own(runner_env, team):  # noqa: F811
    """The goal's allowed tools, for the split it plans. The messages to the owner are another goal's to use."""
    w = await team_world(runner_env, **GRANTS, email_user="set", telegram_bot_token="set")
    w.env.settings._owner_sends_mode, w.env.settings._owner_addresses = "on", ("dana@example.com",)
    goal = await active(w, team=team)
    await w.store.grant_tool(goal.id, "send_email", None, actor="owner", proof="owner")
    tool_guard.install(ToolGuard())
    w.driver.tool_grants = GoalToolGrants(w.db, w.env.settings)
    assert await w.driver.tool_grants.refresh()
    root, _row = await started(w, goal)
    text = (await first_task(w, root)).task
    assert "- send_email: send email" in text and (charter.TEAM_TOOLS_RULE in text) is team
    assert ("may send to the owner without asking" in text) is not team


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


# ---- the files a step may cite ------------------------------------------------------------------------------------


def test_a_teams_input_copies_are_not_files_its_work_wrote(tmp_path):
    scope = evidence.Scope(
        agent_id="a", root_id=uuid.uuid4(), started_at=datetime.now(UTC), workspace_dir=str(tmp_path), team=True
    )
    base = tmp_path / scope.root_dir
    for name in ("inputs/a.md", "tasks/inputs/b.md", "tasks/t1/inputs/c.md", "tasks/t1/inputs/d/e.md", "tasks/t1/f.md"):
        (base / name).parent.mkdir(parents=True, exist_ok=True)
        (base / name).write_text(name)

    def listed(of):
        return {c.ref.removeprefix(f"file:{of.root_dir}/") for c in evidence.files(of)}

    written = {"inputs/a.md", "tasks/inputs/b.md", "tasks/t1/f.md"}
    assert listed(scope) == written
    assert listed(replace(scope, team=False)) == written | {"tasks/t1/inputs/c.md", "tasks/t1/inputs/d/e.md"}


@pytest.mark.postgres_only
@pytest.mark.parametrize("team", [True, False])
async def test_a_decision_turns_tool_holds_the_same_files_back(runner_env, tmp_path, team):  # noqa: F811
    w = await team_world(runner_env, workspace_dir=str(tmp_path))
    if team:
        _goal, root, _row = await team_session(w)
    else:
        root, _row = await started(w, await active(w))
    copy = tmp_path / "intentions" / str(root.id) / "tasks" / "t1" / "inputs" / "c.md"
    copy.parent.mkdir(parents=True)
    copy.write_text("c")
    ref = f"file:intentions/{root.id}/tasks/t1/inputs/c.md"
    turn = await w.chain.turn_context(root.id)
    assert (ref in turn.block) is not team
    plan = turn.tools["goal_plan"][1]
    assert (await plan(steps=[{"text": "Copy c"}]))[1] is False
    first = f"subtask:{await first_result(w, root)}"
    said, refused = await plan(steps=[{"id": "s1", "status": "closed", "evidence": [first, ref]}])
    assert refused is team and ("is not a file of this work" in said) is team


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
    # A team's one-off goal is told that its done claim may be confirmed by the check and finish the goal.
    assert charter.RECORDING_CHECKED in team and charter.RECORDING not in team
    unchecked = team.replace(charter.RECORDING_CHECKED, charter.RECORDING, 1)
    assert unchecked.replace(f"\n{charter.TEAM_LINE}", "", 1) == plain != team


def test_a_team_goal_that_runs_every_day_or_delivers_to_telegram_keeps_the_owners_confirmation_line():
    block = {"plan": [], "journal_rows": [], "spent": 0, "day_spent": 0, "session_n": 1, "session_ended": False}
    daily = SimpleNamespace(**vars(GOAL), daily_at_minute=540)
    delivers = SimpleNamespace(**vars(GOAL), delivery_rule={"step_id": "s1"})
    for goal in (daily, delivers):  # GoalStore.finish_confirmed refuses both, so the words must not promise it
        text = charter.goal_block(goal, **block, citeable=[], team=True).text
        assert charter.RECORDING in text and charter.RECORDING_CHECKED not in text
