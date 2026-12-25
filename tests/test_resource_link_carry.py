"""A member's resource links stay masked past its own run: the links its stored report repeats are kept on its row, the
coordinator's turns mask them in their diagnostic copies, and so does the team log. The result itself keeps them."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import first_result, reset_goal_report_channel  # noqa: F401
from sqlalchemy import select
from test_goal_teams_carrier import DROP
from test_goal_teams_log import copy, end_run, lines
from test_goal_teams_work import run_row, world

from nous.api import runner as runner_module
from nous.api.execution_context import MailTurn
from nous.api.runner import AgentRunner
from nous.handlers.subtask_executor import execute_hardened
from nous.resource_link_privacy import (
    OMITTED,
    diagnostic_copy,
    links_in,
    remember_resource_links,
    resource_link_scope,
)
from nous.storage.models import Subtask

LINK = "https://share.example.test/s/opaque-token/report.pdf"
OTHER = "https://share.example.test/s/other-token/notes.pdf"


class _Stop(Exception):
    pass


async def test_a_turn_joins_the_scope_of_the_work_that_runs_it(monkeypatch):
    seen: list[object] = []

    def resolve_context(*_args, **_kwargs):  # the first thing run_turn does
        seen.append(diagnostic_copy(LINK))
        remember_resource_links({OTHER})
        raise _Stop

    monkeypatch.setattr(runner_module, "resolve_context", resolve_context)
    runner = AgentRunner.__new__(AgentRunner)
    runner._settings = SimpleNamespace(agent_id="a")
    async with resource_link_scope():
        remember_resource_links({LINK})
        with pytest.raises(_Stop):
            await runner.run_turn("s", "m")
        assert seen == [OMITTED]  # seeded from outside
        assert links_in(OTHER) == [OTHER]  # still known once the turn is over


async def test_the_turn_record_masks_a_link_in_what_the_turn_was_given():
    recorded: list[object] = []
    runner = AgentRunner.__new__(AgentRunner)
    runner._tool_call_recorder = SimpleNamespace(record_turn=recorded.append)
    frame = SimpleNamespace(frame_id="task", match_method="default")
    turn = SimpleNamespace(
        frame=frame,
        critic_frame=None,
        critic_verdict=None,
        entity_profiles=None,
        **dict.fromkeys(("recalled_decision_ids", "recalled_fact_ids", "recalled_procedure_ids"), []),
        recalled_episode_ids=[],
    )
    ctx = SimpleNamespace(kind="continuation", parent_session_id=None, mail=MailTurn())
    async with resource_link_scope():
        remember_resource_links({LINK})
        runner._note_turn(
            ctx,
            turn_id=uuid.uuid4(),
            session_id="s",
            turn_number=1,
            turn_context=turn,
            trigger=f"A member reported: {LINK}",
            reply="ok",
            error=None,
            claim_check=None,
            call_indexes=iter([0]),
            started_at=None,
        )
    [record] = recorded
    assert record.trigger_text == f"A member reported: {OMITTED}"


async def test_a_member_run_keeps_the_links_its_report_repeats_and_no_others():
    async def run_turn(**kwargs):
        remember_resource_links({LINK, OTHER})
        _schema, submit = kwargs["extra_tools"]["submit_final_report"]
        await submit(summary=f"The report is ready at {LINK} and was checked page by page.", confidence=0.9)
        return "Report submitted.", MagicMock(), {"input_tokens": 1, "output_tokens": 1, "tool_calls": 1}

    heart = MagicMock()
    heart.subtasks.complete = AsyncMock()
    settings = SimpleNamespace(
        agent_id="a",
        background_model="m",
        subtask_max_attempts=1,
        subtask_report_min_summary_chars=10,
        subtask_tool_call_limit=5,
        subtask_force_tool_on_penultimate=False,
    )
    subtask = SimpleNamespace(
        id=uuid.uuid4(), task="fetch", frame_type="task", model=None, output_format=None, success_criteria=None
    )
    runner = SimpleNamespace(run_turn=run_turn)
    _text, result = await execute_hardened(subtask, "s", runner=runner, heart=heart, settings=settings)
    assert result.ok
    args, kwargs = heart.subtasks.complete.await_args
    assert LINK in args[1]  # the result keeps it
    assert kwargs["metadata_patch"] == {"resource_links": [LINK]}


@pytest.mark.postgres_only
async def test_a_coordinators_turn_masks_the_links_its_members_kept(runner_env, monkeypatch):  # noqa: F811
    w = await world(runner_env, [DROP])
    run, _task = await run_row(w, w.root)
    await end_run(w, run, result=f"Ready: {LINK}", metadata_={**run.metadata_, "resource_links": [LINK]})
    seen: list[object] = []
    real = runner_module.resolve_context

    def resolve_context(*args, **kwargs):  # inside the turn: what its diagnostic copies mask
        seen.append(diagnostic_copy(LINK))
        return real(*args, **kwargs)

    monkeypatch.setattr(runner_module, "resolve_context", resolve_context)
    await first_result(w, w.root)
    assert await w.cont.run_arrival(w.root.id) is not None
    assert seen and set(seen) == {OMITTED}
    async with w.db.session() as s:
        assert await s.scalar(select(Subtask.result).where(Subtask.id == run.id)) == f"Ready: {LINK}"


@pytest.mark.postgres_only
async def test_the_team_log_masks_the_links_a_run_kept(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, _task = await run_row(w, w.root)
    report = {"summary": f"Ready: {LINK}", "findings": [f"also at {OTHER}"]}
    await end_run(w, run, report_jsonb=report, metadata_={**run.metadata_, "resource_links": [LINK]})
    await copy(w)
    [line] = await lines(w, "report")
    assert LINK not in line.body and f"Ready: {OMITTED}" in line.body
    assert OTHER in line.body  # only what the run kept
