"""The first task of a team's session runs no model: it completes with a fixed result, marked synthetic, that only
wakes the coordinator, and that no plan step can cite. The first task of any other goal, and its decision turns' block,
are byte for byte as before."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from f099_support import RecordingBus, claim, env_factory, runner_env  # noqa: F401
from goals_support import active, first_result, reset_goal_report_channel, started  # noqa: F401
from team_support import team_session, team_world
from test_goal_teams_carrier import DROP
from test_goal_tool_grants_boot import GRANTS

from nous import judge as judge_slot
from nous import team_task, worker_options
from nous.api.execution_context import ExecutionContext
from nous.autonomy import tool_guard
from nous.autonomy.tool_guard import ToolGuard
from nous.config import Settings
from nous.goals import charter, evidence
from nous.goals.grants import GoalToolGrants
from nous.handlers import subtask_executor
from nous.handlers.subtask_executor import execute_hardened
from nous.handlers.subtask_worker import SubtaskWorkerPool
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
async def test_the_first_task_of_a_team_is_stamped_as_before(runner_env):  # noqa: F811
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


class _Judge:
    def __init__(self) -> None:
        self.submitted: list = []

    def submit_report(self, subtask_id, **_kw) -> None:
        self.submitted.append(subtask_id)


@pytest.mark.postgres_only
async def test_it_completes_with_a_fixed_result_and_no_model_call(runner_env, monkeypatch):  # noqa: F811
    """No model call, no claim check and no outside judge; one result, so one wake; the result is marked synthetic and
    its finish is left unchecked. The coordinator's first turn is then claimed at once."""
    w = await team_world(runner_env, outside_judge_reports_enabled=True)
    judge, claim_checks = _Judge(), []
    judge_slot.set_current(judge)
    monkeypatch.setattr(subtask_executor, "_check_report_claims", lambda *a, **kw: claim_checks.append(a))
    try:
        _goal, root, row = await team_session(w)
        w.env.heart.result_inbox.set_bus(bus := RecordingBus())
        pool = SubtaskWorkerPool(w.env.runner, w.env.heart, w.env.settings, http_client=w.env.http)
        await pool._process_subtask(await first_task(w, root))
    finally:
        judge_slot.set_current(None)
    task = await first_task(w, root)
    assert (task.status, task.final_outcome, task.tokens_in, task.tokens_out) == ("completed", "completed", 0, 0)
    assert task.result == f"Team session {row.n} started. No work has run in this session."
    assert task.metadata_[team_task.SYNTHETIC_KEY] is True and "finish_check" not in task.metadata_
    assert w.model.calls == [] and judge.submitted == [] and claim_checks == []
    assert [e.type for e in bus.events].count("intention.result_ready") == 1
    assert (await w.env.heart.intentions.get_for_source("subtask", root.source_id)).state == "result_ready"
    got = await claim(w.env, root.id, debounce=60, max_wait=600)  # a team's whole batch is in: no debounce
    assert got is not None and [r.body for r in got.inbox_rows] == [task.result]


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
    assert len(charter.TEAM_CLOSING) <= len(charter.CLOSING)  # the bounds the plain task is held to cover a team's
    block = {**task, "session_n": 1, "session_ended": False, "citeable": []}
    plain, team = charter.goal_block(GOAL, **block).text, charter.goal_block(GOAL, **block, team=True).text
    # A team's one-off goal is told that its done claim may be confirmed by the check and finish the goal.
    assert charter.RECORDING_CHECKED in team and charter.RECORDING not in team
    unchecked = team.replace(charter.RECORDING_CHECKED, charter.RECORDING, 1)
    assert unchecked.replace(f"\n{charter.TEAM_LINE}", "", 1) == plain != team


ROOT_DIR = f"intentions/{uuid.UUID(int=1)}"


def _coordinator_block(goal, **over) -> str:
    """The block of a coordinator's turn of ``goal`` with the longest tools section, its owner sends and a full root."""
    from test_goal_prompt_text import _tools

    values = {"plan": [], "journal_rows": [], "spent": 0, "day_spent": 0, "session_n": 1, "session_ended": False}
    values |= {"citeable": [], "tools": _tools(), "owner_sends": ("send_file",), "root_dir": ROOT_DIR, **over}
    return charter.goal_block(goal, **values, team=True).text


def test_a_coordinators_block_still_fits_with_the_longest_goal_and_its_tools():
    from test_goal_prompt_text import _goal

    goal = _goal(200, 4000, 2000)
    goal.objective = ("<file_ref" * 500)[:4000]  # escaped delimiters: each grows by 3
    text = _coordinator_block(goal)
    assert len(text) <= charter.MAX_BLOCK_CHARS
    for kept in (charter.TEAM_LINE, charter.TEAM_TOOLS_RULE, charter.TOOLS_RULE, "send_file may send to the owner"):
        assert kept in text
    assert "- tool_00" in text  # the tools are still named


FOLDER = f"goals/{uuid.UUID(int=2)}/attachments"


def _pdfs(n: int) -> list[dict]:
    return [
        {
            "id": str(uuid.UUID(int=10 + i)),
            "name": f"Quarterly report {i}.pdf",
            "media_type": "application/pdf",
            "bytes": 300_000,
            "path": f"{FOLDER}/{uuid.UUID(int=10 + i)}.pdf",
            "added_at": "",
        }
        for i in range(n)
    ]


def _refs(n: int) -> list:
    return [
        evidence.Citeable(f"subtask:{uuid.UUID(int=100 + i)}", "a completed subtask of this work") for i in range(n)
    ]


def _mcp_tools() -> list:
    return [charter.ToolLine("mcp__accounting__" + "x" * 45 + f"{i:02d}", "w" * 62) for i in range(20)]


def _resumed(objective, answer_chars, *, files=6, refs=0, tools=None) -> str:
    """Session 2 of a team goal: one 300-character open step and the owner's answer, the goal's files and refs."""
    from test_goal_prompt_text import _goal

    goal = _goal(200, 4_000, 2_000)
    goal.objective = objective
    goal.attachments = _pdfs(files)
    step = {"id": "s1", "text": "S" * 300, "status": "open", "evidence": []}
    answer = SimpleNamespace(seq=5, kind="answer", actor="owner", session_n=1, text="A" * answer_chars)
    more = {} if tools is None else {"tools": tools}
    text = _coordinator_block(goal, plan=[step], journal_rows=[answer], session_n=2, citeable=_refs(refs), **more)
    assert len(text) <= charter.MAX_BLOCK_CHARS
    return text


def _keeps_the_step_the_answer_and_the_files(text: str, answer_chars: int, files: int = 6) -> bool:
    return "S" * 300 in text and "A" * answer_chars in text and (FOLDER in text) is bool(files)


@pytest.mark.parametrize(
    ("objective_chars", "answer_chars", "files", "refs"),
    [
        (3_620, 110, 6, 0),
        (4_000, 110, 6, 0),
        (4_000, 800, 6, 0),
        (4_000, 800, 6, 2),
        (4_000, 900, 6, 0),
        (4_000, 600, 6, 2),  # the independent review's: files, two refs and the tools
        (4_000, 600, 0, 20),  # and with no files, a long list of refs
    ],
)
def test_a_resumed_coordinator_keeps_the_next_step_and_the_owners_answer_before_the_goals_files(
    objective_chars, answer_chars, files, refs
):
    """Session 2: the first task's context reaches no model, so the block must carry the next step, the answer and
    at least the folder of the goal's files; refs take only the room those leave."""
    text = _resumed("o" * objective_chars, answer_chars, files=files, refs=refs)
    assert _keeps_the_step_the_answer_and_the_files(text, answer_chars, files)


def test_the_longest_goal_with_long_service_tool_names_still_fits_and_keeps_its_rules():
    from test_goal_prompt_text import _goal

    goal = _goal(200, 4_000, 2_000)
    goal.objective = ("<file_ref" * 500)[:4000]
    goal.done_when = ("<file_ref" * 80).ljust(2000, "d")
    text = _coordinator_block(goal, tools=_mcp_tools())
    assert len(text) <= charter.MAX_BLOCK_CHARS
    for kept in (charter.TEAM_LINE, charter.TEAM_TOOLS_RULE, charter.TOOLS_RULE, "send_file may send to the owner"):
        assert kept in text
    assert "more allowed tools not listed" in text or "mcp__accounting__" in text


@pytest.mark.parametrize("objective", ["o" * 600, "o" * 4_000, ("<file_ref" * 500)[:4000]])
@pytest.mark.parametrize("tools", [None, "plain", "mcp"])
def test_across_sizes_the_block_never_raises_and_keeps_what_fits(objective, tools):
    """Over a grid of answers, files and refs: never over the bound, never an error; the step and the files' notice
    are always kept, and the answer too whenever it is no longer than 900 characters."""
    from test_goal_prompt_text import _tools

    lines = {None: None, "plain": _tools(), "mcp": _mcp_tools()}[tools]
    for answer_chars in (110, 800, 900, 1_300, 2_000):
        for files in (0, 1, 6, 10):
            for refs in (0, 2, 30):
                text = _resumed(objective, answer_chars, files=files, refs=refs, tools=lines)
                case = (answer_chars, files, refs)
                assert "S" * 300 in text and (FOLDER in text) is bool(files), case
                if answer_chars <= 900:
                    assert _keeps_the_step_the_answer_and_the_files(text, answer_chars, files), case


def test_an_answer_too_long_to_keep_with_the_rest_still_leaves_the_files_notice():
    """The escaped 4,000-character objective, long MCP names, six files and a 1,300-character answer: the step, the
    answer and the files' notice cannot all fit, so the notice and the step stay and the answer takes what is left."""
    text = _resumed(("<file_ref" * 500)[:4000], 1_300, files=6, refs=0, tools=_mcp_tools())
    assert "S" * 300 in text and FOLDER in text


def test_a_team_goal_that_runs_every_day_or_delivers_to_telegram_keeps_the_owners_confirmation_line():
    block = {"plan": [], "journal_rows": [], "spent": 0, "day_spent": 0, "session_n": 1, "session_ended": False}
    daily = SimpleNamespace(**vars(GOAL), daily_at_minute=540)
    delivers = SimpleNamespace(**vars(GOAL), delivery_rule={"step_id": "s1"})
    for goal in (daily, delivers):  # GoalStore.finish_confirmed refuses both, so the words must not promise it
        text = charter.goal_block(goal, **block, citeable=[], team=True).text
        assert charter.RECORDING in text and charter.RECORDING_CHECKED not in text
