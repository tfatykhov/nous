"""A foreground conversation can direct only its own worker."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
import worker_options_baseline as baseline
from f099_support import env_factory, runner_env, say, use  # noqa: F401
from sqlalchemy import select
from test_goal_chat_drafts import chat
from test_worker_options_spawn import _dispatch, _rows

from nous.api.execution_context import ChatDelivery, ExecutionContext
from nous.api.helper_messages import SCHEMA, message_tool
from nous.api.models import Conversation, Message
from nous.handlers.subtask_executor import execute_hardened
from nous.heart.subtasks import corrections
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
async def test_one_answer_inherits_work_rights_and_timeout(runner_env, inline):  # noqa: F811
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
    assert follow.timeout_seconds == run.timeout_seconds and follow.model == run.model
    assert follow.metadata_["worker"] == run.metadata_["worker"]
    assert follow.metadata_["helper"] == {"turn": turn.id, "previous": str(run.id)}
    assert (await env.heart.subtasks.get(run.id)).metadata_["answered_by"] == str(follow.id)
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
    assert not ctx.helper_turn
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
    assert not replace(ctx, outside=True).helper_turn
    ctx.mail.opened = True
    assert not ctx.helper_turn
    await env.heart.subtasks.cancel(run.id)
    assert (await send(run=str(run.id), text=NOTE))[1]
    assert not corrections(await env.heart.subtasks.get(run.id))


async def test_parallel_batch_answers_every_call_before_closing(runner_env):  # noqa: F811
    batch = [use("read_file", path=name) for name in ("one.txt", "two.txt", "three.txt")]
    env, _, ctx, _ = await setup(runner_env, batch, [say("Limit reached.")],
                                 subtask_tool_call_limit=2, subtask_max_attempts=1)
    await spawn(env, ctx)
    await execute(env)
    assert len(env.model.calls) == 2
    closing = env.model.calls[-1]
    assert closing["tools"] is None
    assistant, user = closing["messages"][-2:]
    requested = [b["id"] for b in assistant["content"] if b["type"] == "tool_use"]
    answered = [b["tool_use_id"] for b in user["content"] if b["type"] == "tool_result"]
    assert requested == answered == [b["id"] for b in batch]


async def test_lookup_then_answer_in_own_words_with_normal_limits(runner_env):  # noqa: F811
    answer = "Use the edition printed in March."
    env, _, ctx, send = await setup(runner_env, [BLOCKED], subtask_max_attempts=1)
    run, _, _ = await spawn(env, ctx, only_tools=None)
    saved = await execute(env)
    assert saved.final_outcome == "incomplete_blocked" and saved.attempts == 1
    assert ExecutionContext.for_subtask(saved, "worker").worker_tools is None
    env.model._steps = [
        [use("web_search", query="edition dates")],
        [use("message_helper", run=str(run.id), text=answer)],
        [say("Sent.")],
        [use("submit_final_report", summary=SUMMARY)],
    ]
    lookup = AsyncMock(return_value=("March was the newer edition.", False))
    conversation = Conversation(session_id=ctx.session_id)
    conversation.messages.append(Message(role="user", content=NOTE))
    schema = {"description": "Look up the edition.", "input_schema": {"type": "object", "properties": {}}}
    await env.runner._tool_loop(
        "", conversation, "conversation", session_id=ctx.session_id, context=ctx,
        extra_tools={"web_search": ({"name": "web_search", **schema}, lookup),
                     "message_helper": (SCHEMA, send)},
    )
    lookup.assert_awaited_once()
    [follow] = [r for r in await _rows(env) if r.id != run.id]
    assert answer in follow.task and follow.timeout_seconds == saved.timeout_seconds
    assert (await execute(env)).final_outcome == "completed"


@pytest.mark.parametrize("change", ["cancelled", "expired", "timed_out", "deadline", "permissions", "workflow"])
async def test_refuse_changed_or_finished_work(runner_env, change):  # noqa: F811
    env, turn, ctx, send = await setup(runner_env, [BLOCKED])
    run, _, _ = await spawn(env, ctx)
    saved = await execute(env)
    async with env.db.session() as s:
        row = await s.get(Subtask, run.id)
        if change in ("expired", "cancelled", "deadline"):
            root = await s.scalar(select(Intention).where(Intention.source_id == str(run.id)))
            if change == "deadline":
                root.deadline = saved.completed_at
            elif change == "expired":
                root.root_expired_at = saved.completed_at
            else:
                root.root_cancelled_at = saved.completed_at
        elif change == "timed_out":
            row.status, row.final_outcome = "failed", "timed_out"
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

    async def cancel(heart, brief):
        await env.heart.subtasks.cancel(run.id)
        return None, brief

    monkeypatch.setattr("nous.api.helper_messages.gate_subtask_task", cancel)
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


async def test_lookup_correction_keeps_spawn_guidance_and_rejects_secrets(runner_env, monkeypatch):  # noqa: F811
    env, _, ctx, send = await setup(runner_env)
    run, _, _ = await spawn(env, ctx, only_tools=None)
    guidance = "Use only the public catalogue."

    async def steer(_heart, brief):
        return None, brief + "\\n" + guidance

    monkeypatch.setattr("nous.api.helper_messages.gate_subtask_task", steer)
    assert (await send(run=str(run.id), text="AKIA" + "IOSFODNN7EXAMPLE"))[1]
    assert not (await send(run=str(run.id), text=NOTE))[1]
    assert corrections(await env.heart.subtasks.get(run.id)) == [NOTE + "\\n" + guidance]
