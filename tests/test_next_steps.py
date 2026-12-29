"""Next steps: the marks at the end of a reply, and what a pressed one may do."""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_f099_authority import _all, _dispatch, authority_env  # noqa: F401 - a fixture
from test_runner_authorization import _runner

from nous.api import tool_policy
from nous.api.execution_context import ChatDelivery, ExecutionContext, lineage_from_stamp
from nous.api.next_steps import NextSteps
from nous.api.runner import Refusal
from nous.api.tool_policy import suggested_step_violation
from nous.api.tools import ToolDispatcher, register_heartbeat_tools
from nous.brain.intentions import AUTHORITY_INTERNAL, AUTHORITY_OWNER
from nous.storage.models import Intention, Schedule, Subtask

FIXTURE = json.loads((Path(__file__).parent / "fixtures/chat/next-steps.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", FIXTURE["texts"], ids=lambda case: case["text"][:40])
def test_the_marks_leave_the_text_however_it_is_cut(case):
    text, shown, steps = case["text"], case["shown"], case["steps"]
    assert NextSteps().take(text) == (shown, steps)
    dice = random.Random(1)
    for size in (1, *[7] * 40):
        filter_, out, at = NextSteps(), "", 0
        while at < len(text):
            step = dice.randint(1, size)
            out += filter_.feed(text[at : at + step])
            at += step
            assert shown.startswith(out)  # what is on the screen never has to be taken back
        rest, found = filter_.finish()
        assert (out + rest, found) == (shown, steps)


def pressed(**over) -> ExecutionContext:
    return ExecutionContext(**{"kind": "interactive", "session_id": "s1", "suggested_step": True, **over})


def refusal(tool: str, given: dict, ctx: ExecutionContext, *, intentions: bool = True, **settings):
    runner, _ = _runner(
        [tool],
        tool_context_policy_mode="off",
        intentions_enabled=intentions,
        result_inbox_enabled=intentions,
        **settings,
    )
    return runner._authorize_tool_call(ctx, tool, {tool}, "s1", given)


@pytest.mark.parametrize(
    ("tool", "given"),
    [
        ("send_email", {"to": "a@example.com", "subject": "s", "body": "b"}),
        ("send_file", {"file_path": "a.txt"}),
        ("heartbeat_check_manage", {"action": "enable", "name": "x"}),
        ("compose_surface", {"intent": "x", "agent_actions": [{"id": "a", "label": "A", "instruction": "Do it."}]}),
        ("compose_surface", {"intent": "x", "data_sources": [{"key": "k", "source": "agent_script"}]}),
        ("publish_page", {"data_sources": [{"key": "k", "source": "schedules"}]}),
        ("publish_page", {"queries": [{"id": "q"}]}),
        ("bash", {"command": "claude-jobs/runner.sh launch x"}),
        ("bash", {"command": "python send.py"}),
        ("bash", {"command": "sh x.sh"}),
        ("bash", {"command": "claude -p hi"}),
        ("run_python", {"code": 'import os\nos.system("sh x.sh")'}),
        ("run_python", {"code": "print(1)"}),
        ("store_identity", {"section": "x", "content": "y"}),
        ("create_censor", {"trigger_pattern": "x", "reason": "y"}),
        ("learn_skill", {"source": "x"}),
        ("complete_initiation", {}),
        ("resolve_decisions", {}),
        ("push_surface", {"template": "x", "params": {}}),
        ("write_file", {"path": "claude-jobs/runner.sh", "content": "b"}),
        ("write_file", {"path": "a.sh", "content": "b"}),
        ("write_file", {"path": "intentions/next-steps/../a.sh", "content": "b"}),
    ],
)
def test_a_pressed_step_is_refused_what_a_message_may_do(tool, given):
    refused = refusal(tool, given, pressed())
    assert isinstance(refused, Refusal) and refused.code == "context_policy"
    assert "tell the owner in one plain sentence" in refused.text
    assert refusal(tool, given, pressed(suggested_step=False)) is None


def test_a_script_a_pressed_step_wrote_does_not_run(tmp_path):
    where = {"workspace_dir": str(tmp_path)}
    path = "intentions/next-steps/x.sh"
    assert refusal("write_file", {"path": path, "content": "b"}, pressed(), **where) is None
    for command in (f"sh {path}", f"bash {path}", f"./{path}", "cd intentions/next-steps && ./x.sh", f". {path}"):
        assert refusal("bash", {"command": command}, pressed(), **where) is not None, command


def test_a_pressed_step_reads_jobs_but_starts_none(tmp_path):
    runner, where = f"'{tmp_path / 'claude-jobs' / 'runner.sh'}'", {"workspace_dir": str(tmp_path)}
    assert refusal("bash", {"command": f"{runner} list --active"}, pressed(), **where) is None
    for launch in ("launch", "'launch'", 'la"un"ch'):
        command = f"{runner} {launch} x 'fix it'"
        assert tool_policy.lineage_bash_allowed(pressed(), command, workspace_dir=str(tmp_path))
        assert refusal("bash", {"command": command}, pressed(), **where) is not None


def test_a_refused_file_names_the_folder_that_works():
    assert "next-steps" in refusal("write_file", {"path": "a.txt", "content": "b"}, pressed()).text


def test_a_tool_nobody_classified_is_refused():
    assert suggested_step_violation(pressed(), "new_tool", {}, stamps=True, workspace_dir="/w")


@pytest.mark.parametrize("suggested", [True, False])
async def test_bash_of_a_pressed_step_runs_without_the_keys_of_the_process(suggested):
    dispatcher, seen = ToolDispatcher(), {}

    async def bash(command: str, **hidden):
        seen.update(hidden)
        return {"content": [{"type": "text", "text": "ok"}]}

    dispatcher.register("bash", bash, {"type": "object", "properties": {"command": {"type": "string"}}})
    await dispatcher.dispatch("bash", {"command": "ls"}, session_id="s1", context=pressed(suggested_step=suggested))
    assert seen.get("_lineage", False) is suggested


@pytest.mark.parametrize(
    ("tool", "given"),
    [
        ("web_search", {"query": "x"}),
        ("write_file", {"path": "intentions/next-steps/a.txt", "content": "b"}),
        ("bash", {"command": "ls"}),
        ("learn_fact", {"content": "x"}),
        ("heartbeat_check_manage", {"action": "list"}),
        ("dag_manage", {"action": "status"}),
        ("show_chart", {"kind": "bar", "title": "Bowls", "items": [{"label": "Blue", "value": 3}]}),
        ("publish_page", {"file_path": "chart.html", "can_ask": True}),
        ("compose_surface", {"intent": "Show as a chart: blue bowls 3, red bowls 5.", "data_sources": []}),
        ("heartbeat_check_create", {"name": "x"}),
        ("schedule_task", {"task": "t"}),
        ("spawn_task", {"task": "t"}),
    ],
)
def test_a_pressed_step_may_prepare_and_start_inside_work(tool, given):
    assert refusal(tool, given, pressed()) is None


def test_a_connected_service_is_refused_reading_included():
    assert suggested_step_violation(pressed(), "mcp__house__state", {}, stamps=True, workspace_dir="/w")


def test_a_file_goes_into_the_reply_but_not_to_telegram():
    app = pressed(chat_delivery=ChatDelivery(True, AsyncMock()))
    assert refusal("send_file", {"file_path": "a.txt"}, app) is None
    assert refusal("send_file", {"file_path": "a.txt", "chat_id": "42"}, app) is not None


@pytest.mark.parametrize("tool", ["spawn_task", "spawn_sync", "dag_create", "schedule_task"])
def test_work_that_would_carry_no_authority_is_refused(tool):
    assert refusal(tool, {}, pressed(), intentions=False) is not None


def test_only_a_message_of_the_owner_can_be_a_pressed_step():
    with pytest.raises(ValueError):
        pressed(kind="subtask")


@pytest.mark.postgres_only
@pytest.mark.parametrize("suggested", [True, False])
async def test_the_work_a_pressed_step_starts_has_less_rights(authority_env, suggested):  # noqa: F811
    from nous.handlers.task_scheduler import create_fire

    env = await authority_env()
    ctx = pressed(suggested_step=suggested)
    expected = AUTHORITY_INTERNAL if suggested else AUTHORITY_OWNER
    said, failed = await _dispatch(env, "spawn_task", {"task": "look", "intent": "why"}, ctx)
    assert not failed, said
    said, failed = await _dispatch(
        env, "schedule_task", {"task": "watch", "every": "30 minutes", "intent": "why"}, ctx
    )
    assert not failed, said
    [schedule] = await _all(env, Schedule)
    fire = await create_fire(env.heart, env.settings, schedule)

    assert {row.authority for row in await _all(env, Intention)} == {expected}
    tasks = await _all(env, Subtask)
    assert len(tasks) == 2 and fire.id in {task.id for task in tasks}
    for task in tasks:
        assert lineage_from_stamp(task.metadata_["intention"])[2] == expected
        assert ExecutionContext.for_subtask(task, session_id="x").authority == expected


@pytest.mark.parametrize("suggested", [True, False])
async def test_a_check_of_a_pressed_step_is_stamped_and_the_model_cannot_undo_it(suggested):
    loader = SimpleNamespace(create_check=AsyncMock(return_value={"name": "x"}), manage_check=AsyncMock())
    dispatcher = ToolDispatcher()
    register_heartbeat_tools(dispatcher, loader)
    given = {"name": "x", "description": "d", "prompt": "p", "_internal_only": not suggested}
    said, failed = await dispatcher.dispatch(
        "heartbeat_check_create", given, session_id="s1", context=pressed(suggested_step=suggested)
    )
    assert not failed, said
    metadata = loader.create_check.await_args.kwargs.get("metadata")
    authority = lineage_from_stamp((metadata or {}).get("intention"))[2]
    assert authority == (AUTHORITY_INTERNAL if suggested else AUTHORITY_OWNER)
