"""A foreground conversation can direct only its own worker."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
import worker_options_baseline as baseline
from f099_support import env_factory, runner_env, use  # noqa: F401
from sqlalchemy import select
from test_goal_chat_drafts import chat
from test_worker_options_spawn import _dispatch, _rows

from nous.api.execution_context import ChatDelivery, ExecutionContext
from nous.api.helper_messages import message_tool
from nous.api.runner import _helper_turn
from nous.handlers.subtask_executor import execute_hardened
from nous.heart.subtasks import corrections
from nous.judge import brief_judge
from nous.storage.models import Intention, Subtask

pytestmark = pytest.mark.postgres_only
NOTE = "Compare only dates in 2026."
SUMMARY = "The two editions have different printed dates. The comparison table is ready."
BLOCKED = use("submit_final_report", summary=SUMMARY, incomplete=True, blocked_reason="Which year?")


async def setup(build_runner, *steps, **settings):
    env = await build_runner(*steps, subtask_hardening_enabled=True, **settings)
    baseline.options_on(env.settings)
    turn, _ = await chat(env.db, env, note=NOTE)
    ctx = ExecutionContext("interactive", session_id=turn.session_id, chat_delivery=ChatDelivery(True, AsyncMock(),
                                                                                              owner_turn=turn.id))
    return env, turn, ctx, message_tool(env.db, env.settings, env.runner, turn)[1]


async def spawn(env, ctx, **over):
    args = dict(task="Compare the two editions.", intent="Find the newer edition.", only_tools=["read_file"])
    text, error = await _dispatch(env, env.runner).dispatch("spawn_task", {**args, **over},
                                                           session_id=ctx.session_id, context=ctx)
    rows = await _rows(env)
    assert len(rows) == 1, text
    return rows[0], text, error


async def execute(env):
    run = await env.heart.subtasks.dequeue("test")
    await execute_hardened(run, "worker", heart=env.heart, settings=env.settings, runner=env.runner)
    return await env.heart.subtasks.get(run.id)


@pytest.mark.parametrize("inline", [True, False])
async def test_one_answer_inherits_work_rights_and_limits(runner_env, inline):  # noqa: F811
    env, turn, ctx, send = await setup(runner_env, [BLOCKED], [use("submit_final_report", summary=SUMMARY)])
    run, text, _ = await spawn(env, ctx, await_result=inline)
    if not inline:
        run = await execute(env)
    assert run.final_outcome == "incomplete_blocked", text
    prefix = run.id.hex[:8] if inline else str(run.id)
    responses = await asyncio.gather(*(send(run=prefix, text=NOTE) for _ in range(2)))
    assert sum(not error for _, error in responses) == 1, responses
    [follow] = [r for r in await _rows(env) if r.id != run.id]
    assert run.task in follow.task and SUMMARY in follow.task and "Which year?" in follow.task and NOTE in follow.task
    assert follow.timeout_seconds < run.timeout_seconds and follow.model == run.model
    assert follow.metadata_["worker"] == run.metadata_["worker"]
    limits = follow.metadata_["helper"]
    assert limits["spent"] == run.tokens_in + run.tokens_out
    assert limits["attempts"] == env.settings.subtask_max_attempts - run.attempts
    assert limits["rounds"] == env.settings.max_turns - 1
    assert limits["calls"] == env.settings.subtask_tool_call_limit - run.tool_calls_made
    assert (await execute(env)).final_outcome == "completed"
    assert (await send(run=str(follow.id), text=NOTE))[1]


async def test_running_correction_delivered_once(runner_env):  # noqa: F811
    async def during(_kwargs):
        assert not (await send(run=str(run.id), text=NOTE))[1]
        return [use("read_file", path="missing.md")]

    env, turn, ctx, send = await setup(runner_env, during, [use("submit_final_report", summary=SUMMARY)])
    run, _, _ = await spawn(env, ctx)
    saved = await execute(env)
    assert saved.final_outcome == "completed" and corrections(saved) == [NOTE]
    assert NOTE not in str(env.model.calls[0]) and NOTE in str(env.model.calls[1])


@pytest.mark.parametrize("kind", ["guest", "heartbeat_check", "background", "subtask", "suggested"])
async def test_untrusted_spawner_cannot_claim_an_owner_turn(runner_env, kind):  # noqa: F811
    env, turn, ctx, send = await setup(runner_env)
    if kind == "suggested":
        ctx = replace(ctx, suggested_step=True)
    else:
        ctx = ExecutionContext("interactive" if kind == "guest" else kind, session_id=ctx.session_id)
    assert not _helper_turn(ctx, [])
    run, _, _ = await spawn(env, ctx, _owner_turn=turn.id)
    assert "helper" not in run.metadata_
    assert (await send(run=str(run.id), text=NOTE))[1]


async def test_session_and_origin_checks_and_live_cancellation(runner_env):  # noqa: F811
    env, turn, ctx, send = await setup(runner_env)
    run, _, _ = await spawn(env, ctx)
    other, _ = await chat(env.db, env, note=NOTE)
    foreign = message_tool(env.db, env.settings, env.runner, other)[1]
    assert (await foreign(run=str(run.id), text=NOTE))[1]
    assert (await send(run=str(run.id), text=NOTE, tools=["bash"]))[1]
    assert not _helper_turn(replace(ctx, outside=True), [])
    assert not _helper_turn(ctx, [type("Result", (), {"tool_name": "web_search"})()])
    ctx.mail.opened = True
    assert not _helper_turn(ctx, [])
    await env.heart.subtasks.cancel(run.id)
    assert (await send(run=str(run.id), text=NOTE))[1]
    assert not corrections(await env.heart.subtasks.get(run.id))


async def test_online_needs_verbatim_owner_text_and_check(runner_env, monkeypatch):  # noqa: F811
    env, turn, ctx, send = await setup(runner_env)
    run, _, _ = await spawn(env, ctx, only_tools=["web_search"])
    check = AsyncMock(return_value=brief_judge.BriefVerdict("unavailable"))
    monkeypatch.setattr(brief_judge, "check_brief", check)
    assert (await send(run=str(run.id), text="Other private notes"))[1]
    check.assert_not_called()
    assert (await send(run=str(run.id), text=NOTE))[1]
    assert not corrections(await env.heart.subtasks.get(run.id))
    check.return_value = brief_judge.BriefVerdict("clean")
    assert not (await send(run=str(run.id), text=NOTE))[1]


async def test_no_continuation_after_attempt_budget(runner_env):  # noqa: F811
    env, turn, ctx, send = await setup(runner_env, [BLOCKED], subtask_max_attempts=1)
    run, _, _ = await spawn(env, ctx)
    assert (await execute(env)).final_outcome == "incomplete_blocked"
    reason, error = await send(run=str(run.id), text=NOTE)
    assert error and "limit" in reason and len(await _rows(env)) == 1


@pytest.mark.parametrize("change", ["cancelled", "expired", "timed_out", "limits", "permissions", "workflow"])
async def test_refuse_changed_or_finished_work(runner_env, change):  # noqa: F811
    env, turn, ctx, send = await setup(runner_env, [BLOCKED])
    run, _, _ = await spawn(env, ctx)
    saved = await execute(env)
    async with env.db.session() as s:
        row = await s.get(Subtask, run.id)
        if change in ("expired", "cancelled"):
            root = await s.scalar(select(Intention).where(Intention.source_id == str(run.id)))
            if change == "expired":
                root.root_expired_at = saved.completed_at
            else:
                root.root_cancelled_at = saved.completed_at
        elif change == "timed_out":
            row.status, row.final_outcome = "failed", "timed_out"
        elif change == "limits":
            row.tool_calls_made = env.settings.subtask_tool_call_limit
        elif change == "permissions":
            env.settings._worker_options_mode = "off"
        else:
            row.metadata_ = {**row.metadata_, "dag_id": str(run.id)}
        await s.commit()
    answer, error = await send(run=str(run.id), text=NOTE)
    assert error and len(await _rows(env)) == 1, answer


async def test_correction_rechecks_after_cancellation_during_filter(runner_env, monkeypatch):  # noqa: F811
    env, turn, ctx, send = await setup(runner_env)
    run, _, _ = await spawn(env, ctx, only_tools=["web_search"])

    async def cancel(*args):
        await env.heart.subtasks.cancel(run.id)
        return brief_judge.BriefVerdict("clean")

    monkeypatch.setattr(brief_judge, "check_brief", cancel)
    assert (await send(run=str(run.id), text=NOTE))[1]
    assert not corrections(await env.heart.subtasks.get(run.id))


async def test_answer_without_intentions_keeps_the_same_scope(runner_env):  # noqa: F811
    env, turn, ctx, send = await setup(runner_env, [BLOCKED], intentions_enabled=False, continuation_enabled=False)
    run, _, _ = await spawn(env, ctx)
    assert (await execute(env)).final_outcome == "incomplete_blocked"
    note, error = await send(run=str(run.id), text=NOTE)
    assert not error, note
    [next_run] = [r for r in await _rows(env) if r.id != run.id]
    assert next_run.parent_session_id == ctx.session_id and "intention" not in next_run.metadata_


async def test_correction_gate_and_expired_clock(runner_env, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from nous.api import helper_messages

    env, turn, ctx, send = await setup(runner_env)
    run, _, _ = await spawn(env, ctx)
    reject = AsyncMock(return_value=("Denied.", ""))
    monkeypatch.setattr(helper_messages, "gate_subtask_task", reject)
    assert (await send(run=str(run.id), text=NOTE))[1]
    reject.assert_awaited_once()
    async with env.db.session() as s:
        row = await s.get(Subtask, run.id)
        row.status, row.started_at = "running", datetime.now(UTC) - timedelta(days=1)
        await s.commit()
    assert (await send(run=str(run.id), text=NOTE))[1]
    reject.assert_awaited_once()
    assert not corrections(await env.heart.subtasks.get(run.id))
