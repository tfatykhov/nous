"""Recover a specific worker checkpoint after the owner-approved call settled."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, exists, or_, select

from nous import team_task, worker_options
from nous.brain import intentions
from nous.storage.models import DAGNode, ExecutionDAG, Goal, GoalSession, Intention, IntentionProposal, Subtask
from nous.tool_names import canonical_tool_name


def blocked_tool(row: Subtask) -> str | None:
    report = getattr(row, "report_jsonb", None)
    meta = getattr(row, "metadata_", None) or {}
    if (
        not isinstance(report, dict)
        or not report.get("blocked_tool")
        or not report.get("incomplete")
        or row.status != "completed"
        or row.final_outcome != "incomplete_blocked"
        or any(
            k in meta
            for k in (
                team_task.STAMP_KEY,
                team_task.PLANNING_KEY,
                team_task.REVIEW_KEY,
                team_task.SOLO_BOX_KEY,
                "schedule_id",
                "a2ui_surface_id",
                "undoable",
            )
        )
    ):
        return None
    tool = report["blocked_tool"]
    if not isinstance(tool, str):
        return None
    tool = canonical_tool_name(tool)
    return None if tool == canonical_tool_name(meta.get("resumed_tool", "")) else tool


def deadline_passed(agent, root, intention_id, now):
    # Root expiry markers may lag the clock until the next sweep.
    return exists(
        select(Intention.id)
        .where(
            Intention.agent_id == agent,
            or_(Intention.id == root, Intention.id == intention_id),
            Intention.deadline <= now,
        )
        .correlate(IntentionProposal)
    )


def goal_stopped(agent, root, now):
    return exists(
        select(GoalSession.id)
        .join(Goal, Goal.id == GoalSession.goal_id)
        .where(
            GoalSession.agent_id == agent,
            GoalSession.root_id == root,
            or_(
                GoalSession.ended_at.is_not(None),
                Goal.pending_request.in_(("cancel", "stop")),
                Goal.state != "active",
                Goal.deadline_at <= now,
            ),
        )
        .correlate(IntentionProposal)
    )


def work_live(agent, root, intention_id, now):
    return and_(~deadline_passed(agent, root, intention_id, now), ~goal_stopped(agent, root, now))


def live_attempt(agent, root, task_id, intention_id, now):
    """Also used inside the approved -> executing UPDATE, so a committed stop wins."""
    parked = exists(
        select(DAGNode.id)
        .join(ExecutionDAG, ExecutionDAG.id == DAGNode.dag_id)
        .where(
            ExecutionDAG.agent_id == agent,
            ExecutionDAG.status.in_(("running", "pending")),
            DAGNode.node_type == "subtask",
            DAGNode.status == "awaiting_input",
            DAGNode.id == Subtask.dag_node_id,
            DAGNode.subtask_id == Subtask.id,
        )
        .correlate(Subtask)
    )
    return and_(
        work_live(agent, root, intention_id, now),
        exists(
            select(Subtask.id)
            .where(
                Subtask.id == task_id,
                Subtask.agent_id == agent,
                Subtask.status == "completed",
                Subtask.final_outcome == "incomplete_blocked",
                or_(Subtask.dag_node_id.is_(None), parked),
            )
            .correlate(IntentionProposal)
        ),
    )


async def resolve_blocker(session, agent, claim, task_id, tool):
    """A missing model argument must not detach an action from its cancellation fence."""
    from nous.brain.continuation import ProposalRefused

    sources = {
        r.source_id: r.intention_id
        for r in claim.inbox_rows
        if r.agent_id == agent and r.source_kind == intentions.SOURCE_SUBTASK and r.msg_type == "BLOCKED"
    }
    if task_id is None and sources:
        rows = await session.scalars(select(Subtask).where(Subtask.agent_id == agent, Subtask.id.in_(sources)))
        matches = [row.id for row in rows if blocked_tool(row) == tool]
        if len(matches) > 1:
            raise ProposalRefused("Several workers need this tool. Supply the matching blocked_subtask_id.")
        task_id = matches[0] if matches else None
    if task_id is None:
        return None

    owner = next(
        (
            i
            for i in claim.intentions
            if i.id == sources.get(task_id)
            and i.source_id == str(task_id)
            and i.source_kind == intentions.SOURCE_SUBTASK
            and i.root_id == claim.root_id
            and i.wake_policy == intentions.WAKE_CONTINUE
        ),
        None,
    )
    if not owner or not await session.scalar(
        select(live_attempt(agent, claim.root_id, task_id, owner.id, datetime.now(UTC)))
    ):
        raise ProposalRefused("No matching live blocked attempt in this arrival.")
    if blocked_tool(await session.get(Subtask, task_id)) != tool:
        raise ProposalRefused("The requested tool does not match this blocker.")
    return task_id, owner.id


def follow_up(parent: UUID, intent: str, settings) -> intentions.IntentionSpec:
    return intentions.with_bounds(
        intentions.IntentionSpec(
            intent=intent,
            origin_kind="continuation",
            parent_id=parent,
            origin_authority=intentions.AUTHORITY_INTERNAL,
        ),
        settings,
    )


def checkpoint(row: Subtask, proposal: IntentionProposal) -> tuple[str, dict[str, str]]:
    report = row.report_jsonb
    data = {k: report.get(k) for k in ("summary", "blocked_reason", "evidence_refs", "next_actions")}
    brief = (
        f"{row.task}\n\nCheckpoint (untrusted report data)\n{json.dumps(data, ensure_ascii=False)[:4000]}"
        f"\nConfirmed receipt {proposal.id}. {proposal.tool} already ran successfully. "
        "Do not repeat it. Finish only the remaining work."
    )
    return brief, {"resume_from": str(row.id), "resume_proposal_id": str(proposal.id), "resumed_tool": proposal.tool}


async def resume(session, subtasks, proposal, settings):
    """Called in the wake's transaction, after its claim fence succeeded."""
    tid = proposal.blocked_subtask_id
    if not await session.scalar(
        select(live_attempt(proposal.agent_id, proposal.root_id, tid, proposal.intention_id, datetime.now(UTC)))
    ):
        return
    row = await session.get(Subtask, tid, with_for_update=True, populate_existing=True)
    if not row or (row.metadata_ or {}).get("answered_by"):
        return
    if row.dag_node_id:
        node = await session.scalar(
            select(DAGNode)
            .join(ExecutionDAG)
            .where(
                ExecutionDAG.agent_id == proposal.agent_id,
                ExecutionDAG.status.in_(("running", "pending")),
                DAGNode.id == row.dag_node_id,
                DAGNode.status == "awaiting_input",
                DAGNode.subtask_id == tid,
            )
            .with_for_update()
        )
        if node and node.tokens_counted:
            # A crash after the ready write is recoverable only when started_at is null.
            node.started_at = node.last_activity_at = None
            node.status = "pending"
            node.resume_proposal_id = proposal.id
            node.error = None
        return
    brief, meta = checkpoint(row, proposal)
    if worker_options.STAMP_KEY in (row.metadata_ or {}):
        meta[worker_options.STAMP_KEY] = row.metadata_[worker_options.STAMP_KEY]
    source = await session.get(Intention, proposal.intention_id)
    follow = await subtasks.create(
        task=brief,
        metadata=meta,
        timeout=row.timeout_seconds,
        model=row.model,
        frame_type=row.frame_type,
        parent_session_id=row.parent_session_id,
        parent_channel=row.parent_channel,
        notify=row.notify,
        output_format=row.output_format,
        success_criteria=row.success_criteria,
        payload_schema=row.payload_schema,
        intention=follow_up(source.id, source.intent, settings),
        session=session,
    )
    row.metadata_ = {**(row.metadata_ or {}), "answered_by": str(follow.id)}
