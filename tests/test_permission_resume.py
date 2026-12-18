"""A blocked worker may request help, never approve or widen its own authority."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from f099_support import (
    ask_with_proposals,
    claim,
    commit_ask,
    env_factory,  # noqa: F401
    make_child,
    make_dag,
    make_root,
    record,
    register_send_email,
    runner_env,  # noqa: F401
    set_intention,
    stage,
    use,
)
from sqlalchemy import select
from test_f099_phase2d_actions import STAGED_ARGS, _cont

from nous.api.execution_context import ExecutionContext
from nous.autonomy import tool_guard
from nous.brain import continuation, permission_resume
from nous.brain.intentions import IntentionLimitReached
from nous.dag.orchestrator import DAGOrchestrator
from nous.heart.result_inbox import record_subtask_result
from nous.heart.subtask_report import SubtaskReport
from nous.heartbeat.dynamic import DynamicCheckLoader
from nous.heartbeat.registry import CheckRegistry
from nous.storage.models import IntentionProposal, Subtask

pytestmark = pytest.mark.postgres_only


async def test_proposal_checks_actual_call(runner_env):  # noqa: F811
    env = await runner_env()
    ctx = ExecutionContext(
        kind="continuation", authority="internal_only", intention_id=uuid.uuid4(), root_intention_id=uuid.uuid4()
    )
    tool_guard.install(tool_guard.ToolGuard(locked={"browser_task"}))
    check = env.runner.proposal_problem
    assert check(ctx, "write_file", {"path": "reports/today.md", "content": "ok"}) is None
    assert check(ctx, "write_file", {"path": "../other", "content": "x"})
    assert "locked" in check(ctx, "browser_task", {})
    assert "yourself" in check(ctx, "web_search", {})

    from nous.handlers.continuation_runner import ArrivalState, make_propose_action_executor

    register_send_email(env)
    tool_guard.install(tool_guard.ToolGuard(locked={"send_email"}))
    stage_call = AsyncMock()
    propose = make_propose_action_executor(
        ArrivalState(),
        ctx=ctx,
        dispatcher=env.runner._dispatcher,
        stage=stage_call,
        preview=check,
    )
    message, failed = await propose(tool="send_email", arguments=STAGED_ARGS, rationale="Send")
    assert failed and "locked" in message
    stage_call.assert_not_awaited()


async def test_receipt_after_restart(runner_env):  # noqa: F811
    env = await runner_env()
    sent = register_send_email(env)
    asked = await ask_with_proposals(env)
    (pid,) = asked.ids
    out = await _cont(env).decide_proposal(pid, approve=True, actor="telegram:42")
    assert out.state == "executed" and out.woke_arrival
    got = await claim(env, asked.root.id)
    with pytest.raises(continuation.ProposalRefused, match="executed"):
        await stage(env, got, arguments=STAGED_ARGS)
    again = _cont(env)._stager(got)
    with pytest.raises(continuation.ProposalRefused):
        await again("send_email", STAGED_ARGS, "repeat", repeat_of=uuid.uuid4())
    repeat = await again("send_email", STAGED_ARGS, "second delivery", repeat_of=pid)
    async with env.db.session() as session:
        proposal = await session.get(IntentionProposal, repeat)
        assert proposal.state == "staged" and str(pid) in proposal.rationale
    assert await stage(env, got, arguments={**STAGED_ARGS, "subject": "Different"}) != pid
    assert len(sent) == 1


async def test_completion_only_for_the_owning_run(runner_env):  # noqa: F811
    env = await runner_env()
    model = AsyncMock()
    registry = CheckRegistry()
    loader = DynamicCheckLoader(env.db, registry, runner=model, agent_id=env.agent)
    dag, store = await make_dag(env, status="running", parent=await make_root(env))
    await store.update_node(dag.nodes[0].id, node_type="check", tools=["heartbeat_check_manage"])
    dag = await store.get_dag(dag.id)
    orch = DAGOrchestrator(store, env.heart.subtasks, loader, settings=env.settings)
    await orch._launch_check_node(dag.nodes[0], dag)
    name = (await store.get_dag(dag.id)).nodes[0].check_name
    check = registry.get_check(name)
    for response in ('{"complete_check":true}', '{"complete_check":"true","has_findings":false}', "invalid"):
        model.run_turn.return_value = (response, None, {})
        assert not (await check.run()).self_disabled
    complete = '{"complete_check":true,"has_findings":false,"findings":[]}'
    model.run_turn.return_value = (complete, SimpleNamespace(refuse_active=True), {})
    assert not (await check.run()).self_disabled
    model.run_turn.return_value = (complete, None, {})
    assert (await check.run()).self_disabled
    assert registry.get_check(name) is None
    assert "heartbeat_check_manage" not in model.run_turn.call_args.args[1]


def test_blocked_tool_requires_incomplete_report():
    with pytest.raises(ValueError):
        SubtaskReport(summary="done", blocked_tool="send_email")
    assert SubtaskReport(summary="draft", incomplete=True, blocked_tool="send_email").blocked_tool == "send_email"


def test_worker_blocker_uses_the_same_name_as_the_proposal():
    row = Subtask(
        status="completed",
        final_outcome="incomplete_blocked",
        report_jsonb={"incomplete": True, "blocked_tool": "resolve_decision"},
    )
    assert permission_resume.blocked_tool(row) == "resolve_decisions"
    row.metadata_ = {"resumed_tool": "resolve_decisions"}
    assert permission_resume.blocked_tool(row) is None


async def _block(env, tid):
    report = SubtaskReport(
        summary="Draft ready",
        incomplete=True,
        blocked_tool="send_email",
        blocked_reason="Cannot send",
        next_actions=["Finish summary"],
        evidence_refs=["draft.md"],
    )
    await env.heart.subtasks.complete(
        tid, "Draft ready", final_outcome="incomplete_blocked", report_jsonb=report.model_dump(), tokens_in=5
    )
    return await env.heart.subtasks.get(tid)


async def _ask(env, root, tid):
    got = await claim(env, root.id)
    assert str(tid) in got.inbox_rows[0].body
    stage_call = _cont(env)._stager(got)
    with pytest.raises(continuation.ProposalRefused):
        await stage_call("send_email", STAGED_ARGS, "Send", blocked_subtask_id=uuid.uuid4())
    pid = await stage_call("send_email", STAGED_ARGS, "Send", blocked_subtask_id=tid)
    await commit_ask(env, got)
    return pid


async def test_resume_after_restart_and_queue_pressure(runner_env, monkeypatch):  # noqa: F811
    env = await runner_env()
    sent = register_send_email(env, text="private response")
    root = await make_root(env)
    child = await make_child(env, root)
    row = await _block(env, uuid.UUID(child.source_id))
    await record_subtask_result(env.heart.result_inbox, row, env.settings)
    pid = await _ask(env, root, row.id)
    assert (await _cont(env).decide_proposal(pid, approve=True, actor="telegram:42")).woke_arrival
    with monkeypatch.context() as patch:
        patch.setattr("nous.heart.subtasks._MAX_PENDING", 0)
        assert await _cont(env).run_arrival(root.id) is None
    results = await asyncio.gather(*(_cont(env).run_arrival(root.id) for _ in range(2)))
    assert sum(result is not None for result in results) == 1
    assert await _cont(env).run_arrival(root.id) is None
    async with env.db.session() as session:
        (resumed,) = (
            await session.scalars(
                select(Subtask).where(
                    Subtask.agent_id == env.agent, Subtask.metadata_["resume_proposal_id"].astext == str(pid)
                )
            )
        ).all()
    assert resumed.metadata_["intention"]["authority"] == "internal_only"
    assert resumed.metadata_["resume_from"] == str(row.id)
    assert "Finish summary" in resumed.task and "draft.md" in resumed.task
    assert "private response" not in resumed.task
    assert len(sent) == 1


@pytest.mark.parametrize("decision", ["cancel", "approve", "reject"])
async def test_parked_dag_approval(runner_env, decision):  # noqa: F811
    env = await runner_env()
    sent = register_send_email(env)
    root = await make_root(env)
    dag, store = await make_dag(env, status="running", parent=root)
    orch = DAGOrchestrator(store, env.heart.subtasks, settings=env.settings)
    node = dag.nodes[0]
    await orch._launch_subtask_node(node, dag)
    dag = await store.get_dag(dag.id)
    node = dag.nodes[0]
    row = await _block(env, node.subtask_id)
    await orch._sync_subtask_node(node, dag)
    assert node.status == "awaiting_input"
    await orch._poll_awaiting_input(dag)
    pid = await _ask(env, root, row.id)
    if decision == "cancel":
        await store.update_dag_status(dag.id, "cancelled")
    outcome = await _cont(env).decide_proposal(pid, approve=decision != "reject", actor="telegram:42")
    if decision == "reject":
        assert not sent and outcome.state == "rejected"
        got = await claim(env, root.id)
        with pytest.raises(continuation.ProposalRefused, match="rejected"):
            await stage(env, got, arguments=STAGED_ARGS)
        await _cont(env)._commit(
            got,
            resolution=continuation.Resolution("drop", "Rejected", False, 1.0),
            outcome=continuation.OUTCOME_RESOLVED,
        )
        # A poll from the old attempt must not fail a replacement waiting on its own request.
        await store.update_node(node.id, subtask_id=uuid.uuid4())
        await orch._poll_awaiting_input(dag)
        assert (await store.get_dag(dag.id)).nodes[0].status == "awaiting_input"
        await store.update_node(node.id, subtask_id=row.id)
        await orch._poll_awaiting_input(dag)
        assert node.status == "failed"
        return
    if decision == "cancel":
        assert not sent and outcome.state == "cancelled"
        return
    assert outcome.state == "executed"
    assert await _cont(env).run_arrival(root.id)
    dag = await store.get_dag(dag.id)
    assert dag.nodes[0].status == "pending"
    assert dag.nodes[0].started_at is None  # stale-ready recovery requires this after a crash
    await orch._launch_subtask_node(dag.nodes[0], dag)
    again = (await store.get_dag(dag.id)).nodes[0]
    resumed = await env.heart.subtasks.get(again.subtask_id)
    assert resumed.metadata_["resume_proposal_id"] == str(pid)
    assert "Finish summary" in resumed.task and len(sent) == 1
    await env.heart.subtasks.complete(resumed.id, "done", final_outcome="completed")
    await orch._sync_subtask_node(again, dag)
    assert again.status == "completed"


async def test_real_child_preview_uses_parent_authority(runner_env):  # noqa: F811
    from nous.api.tools import _worker_preview
    from nous.brain.intentions import IntentionSpec

    env = await runner_env()
    root = await make_root(env)
    child = await make_child(env, root)
    spec = IntentionSpec(intent="read", origin_kind="continuation", parent_id=child.id)
    offered = env.runner._dispatcher.available_tools
    env.runner._dispatcher.available_tools = lambda frame: [*offered(frame), {"name": "browser_task"}]
    for dag in (True, False):
        note = await _worker_preview(env.runner, env.db, env.settings, spec, ["browser_task"], "task", dag=dag)
        assert "browser_task" in note
    env.runner.set_goal_lift(lambda ctx, name: ctx.root_intention_id == root.id and name == "browser_task")
    assert await _worker_preview(env.runner, env.db, env.settings, spec, ["browser_task"], "task") is None


async def test_prior_success_does_not_force_another_ask(runner_env):  # noqa: F811
    env = await runner_env(
        [use("propose_action", tool="send_email", arguments=STAGED_ARGS, rationale="Send")],
        [use("resolve_intention", decision="report", note="Delivered", progress=True, confidence=0.9)],
    )
    sent = register_send_email(env)
    asked = await ask_with_proposals(env)
    (pid,) = asked.ids
    await _cont(env).decide_proposal(pid, approve=True, actor="telegram:42")
    # A grant added between turns does not turn a request for a receipt into a second send.
    env.runner.set_goal_lift(lambda ctx, name: name == "send_email")
    assert await _cont(env).run_arrival(asked.root.id)
    assert "Earlier receipt" in str(env.model.calls[-1]["messages"])
    async with env.db.session() as session:
        assert list(
            await session.scalars(select(IntentionProposal.id).where(IntentionProposal.agent_id == env.agent))
        ) == [pid]
    assert len(sent) == 1 and len(env.model.calls) == 2


async def test_two_step_dag_resumes_only_the_remainder(runner_env, monkeypatch):  # noqa: F811
    from nous.brain.intentions import IntentionSpec
    from nous.dag.schemas import DAGCreateRequest, DAGEdgeSpec, DAGNodeSpec
    from nous.dag.store import DAGStore

    env = await runner_env()
    sent = register_send_email(env)
    root = await make_root(env)
    store = DAGStore(env.db, env.agent, env.settings)
    dag = await store.create(
        DAGCreateRequest(
            name="report",
            nodes=[DAGNodeSpec(name=name, type="subtask", instructions=name) for name in ("draft", "deliver")],
            edges=[DAGEdgeSpec(from_node="draft", to_node="deliver")],
        ),
        intention=IntentionSpec(
            intent="Report", origin_kind="continuation", parent_id=root.id, origin_authority="internal_only"
        ),
    )
    orch = DAGOrchestrator(store, env.heart.subtasks, settings=env.settings)
    await orch.start_dag(dag.id)

    async def step(name):
        return next(n for n in (await store.get_dag(dag.id)).nodes if n.name == name)

    first = await step("draft")
    await env.heart.subtasks.complete(first.subtask_id, "draft", final_outcome="completed", tokens_in=3)
    await orch.tick()
    blocked = await _block(env, (await step("deliver")).subtask_id)
    await orch.tick()
    assert (await step("deliver")).status == "awaiting_input"
    pid = await _ask(env, root, blocked.id)
    await _cont(env).decide_proposal(pid, approve=True, actor="telegram:42")
    assert await _cont(env).run_arrival(root.id)
    # Simulate launch failures before a new worker exists, then a crash after marking it ready.
    fresh = DAGOrchestrator(store, env.heart.subtasks, settings=env.settings)
    for _ in range(2):
        await store.update_node(blocked.dag_node_id, status="failed", error="launch failed")
        await fresh.retry_node(dag.id, "deliver")
    await store.update_node(blocked.dag_node_id, status="ready")
    monkeypatch.setattr("nous.dag.orchestrator._STALE_READY_GRACE_SECONDS", 0)
    await fresh.tick()
    await fresh.tick()
    resumed = await step("deliver")
    assert resumed.subtask_id != blocked.id and resumed.status == "running"
    await env.heart.subtasks.complete(resumed.subtask_id, "delivered", final_outcome="completed", tokens_in=7)
    await fresh.tick()
    final = await store.get_dag(dag.id)
    assert final.status == "completed" and final.tokens_consumed == 15
    assert (await step("draft")).subtask_id == first.subtask_id
    assert len(sent) == 1


async def test_missing_link_cannot_bypass_dag_cancellation(runner_env):  # noqa: F811
    env = await runner_env()
    sent = register_send_email(env)
    root = await make_root(env)
    dag, store = await make_dag(env, status="running", parent=root)
    orch = DAGOrchestrator(store, env.heart.subtasks, settings=env.settings)
    await orch._launch_subtask_node(dag.nodes[0], dag)
    dag = await store.get_dag(dag.id)
    await _block(env, dag.nodes[0].subtask_id)
    await orch._sync_subtask_node(dag.nodes[0], dag)
    got = await claim(env, root.id)
    pid = await _cont(env)._stager(got)("send_email", STAGED_ARGS, "Send")
    await commit_ask(env, got)
    await store.update_dag_status(dag.id, "cancelled")
    outcome = await _cont(env).decide_proposal(pid, approve=True, actor="telegram:42")
    assert not sent and outcome.state == "cancelled"


async def test_ambiguous_blocker_needs_an_id(runner_env):  # noqa: F811
    env = await runner_env()
    root = await make_root(env)
    for _ in range(2):
        child = await make_child(env, root)
        row = await _block(env, uuid.UUID(child.source_id))
        await record_subtask_result(env.heart.result_inbox, row, env.settings)
    got = await claim(env, root.id)
    with pytest.raises(continuation.ProposalRefused, match="blocked_subtask_id"):
        await _cont(env)._stager(got)("send_email", STAGED_ARGS, "Send")


async def _resumed(env, pid):
    async with env.db.session() as session:
        return (
            await session.scalars(
                select(Subtask).where(
                    Subtask.agent_id == env.agent, Subtask.metadata_["resume_proposal_id"].astext == str(pid)
                )
            )
        ).all()


@pytest.mark.parametrize("shape", ["root_is_the_worker", "child_after_continue"])
async def test_resume_when_the_blocked_worker_was_the_last_open_work(runner_env, shape):  # noqa: F811
    # Prod shape: nothing else is open on the root, so the receipt's continue must not end it before the resume.
    env = await runner_env()
    sent = register_send_email(env)
    root = await make_root(env)
    worker = root
    if shape == "child_after_continue":
        await record(env, root)
        got = await claim(env, root.id)
        worker = await make_child(env, root)
        await _cont(env)._commit(
            got, resolution=continuation.Resolution("continue", "spawned", True, 1.0),
            outcome=continuation.OUTCOME_RESOLVED,
        )
    row = await _block(env, uuid.UUID(worker.source_id))
    await record_subtask_result(env.heart.result_inbox, row, env.settings)
    pid = await _ask(env, root, row.id)
    assert (await _cont(env).decide_proposal(pid, approve=True, actor="telegram:42")).woke_arrival
    assert await _cont(env).run_arrival(root.id)
    assert len(await _resumed(env, pid)) == 1 and len(sent) == 1


async def test_a_resume_that_cannot_start_falls_back_to_a_turn(runner_env, monkeypatch):  # noqa: F811
    env = await runner_env()
    register_send_email(env)
    root = await make_root(env)
    child = await make_child(env, root)
    row = await _block(env, uuid.UUID(child.source_id))
    await record_subtask_result(env.heart.result_inbox, row, env.settings)
    pid = await _ask(env, root, row.id)
    await _cont(env).decide_proposal(pid, approve=True, actor="telegram:42")
    monkeypatch.setattr(permission_resume, "resume", AsyncMock(side_effect=IntentionLimitReached("too deep")))
    cont = _cont(env)
    cont._turn = AsyncMock(return_value="turned")
    assert await cont.run_arrival(root.id) == "turned"
    assert await _resumed(env, pid) == []


async def test_no_resume_after_root_closes_between_wake_and_launch(runner_env):  # noqa: F811
    env = await runner_env()
    register_send_email(env)
    root = await make_root(env)
    dag, store = await make_dag(env, status="running", parent=root)
    orch = DAGOrchestrator(store, env.heart.subtasks, settings=env.settings)
    await orch._launch_subtask_node(dag.nodes[0], dag)
    dag = await store.get_dag(dag.id)
    old = await _block(env, dag.nodes[0].subtask_id)
    await orch._sync_subtask_node(dag.nodes[0], dag)
    pid = await _ask(env, root, old.id)
    await _cont(env).decide_proposal(pid, approve=True, actor="telegram:42")
    assert await _cont(env).run_arrival(root.id)
    await set_intention(env, root.id, root_cancelled_at=datetime.now(UTC))
    dag = await store.get_dag(dag.id)
    await orch._launch_subtask_node(dag.nodes[0], dag)
    current = (await store.get_dag(dag.id)).nodes[0]
    assert current.subtask_id == old.id and current.status != "running"


async def test_same_claim_distinguishes_json_booleans_from_numbers(runner_env):  # noqa: F811
    env = await runner_env()
    root = await make_root(env)
    from f099_support import record

    await record(env, root)
    got = await claim(env, root.id)
    a = await stage(env, got, arguments={"value": [True]})
    b = await stage(env, got, arguments={"value": [1]})
    assert a != b


@pytest.mark.parametrize("expired", ["root", "child"])
async def test_no_dispatch_after_deadline_before_sweep(runner_env, expired):  # noqa: F811
    env = await runner_env()
    sent = register_send_email(env)
    root = await make_root(env)
    child = await make_child(env, root)
    row = await _block(env, uuid.UUID(child.source_id))
    await record_subtask_result(env.heart.result_inbox, row, env.settings)
    pid = await _ask(env, root, row.id)
    await set_intention(
        env, root.id if expired == "root" else child.id, deadline=datetime.now(UTC) - timedelta(seconds=1)
    )
    outcome = await _cont(env).decide_proposal(pid, approve=True, actor="telegram:42")
    assert not sent and outcome.state == "expired"
