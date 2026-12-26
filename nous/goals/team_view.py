"""What the owner sees of a goal's team (``GET /goals/{ref}/team``): one session, its tasks as they stand now, its
numbers and the log's lines after a cursor, read in one transaction; and for the list of teams (``GET /teams``) the
latest session of each goal and how many members it named."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nous.api.tool_classes import mcp_tool_identity
from nous.autonomy.tool_labels import tool_label
from nous.brain import continuation, intentions
from nous.goals import review_flow, spend, team_log
from nous.goals import team as goal_team
from nous.goals.team_work import BLOCKED, WAITING, TaskView, never_done, task_files, tasks_of, waits_on
from nous.llm.jobs import override
from nous.storage.models import (
    Goal,
    GoalSession,
    Intention,
    IntentionArrival,
    IntentionProposal,
    Subtask,
    TeamMessage,
    TeamTask,
)

MESSAGES_MAX = 200
DECISIONS_MAX = 100

# What the coordinator of a session does now, from its rows.
PLANNING, DECIDING, OWNER, RESULTS, BETWEEN, ENDED = "planning", "deciding", "owner", "results", "between", "ended"


def _iso(at: datetime | None) -> str | None:
    return None if at is None else at.isoformat()


def limits_of(goal: Goal) -> dict[str, int | None]:
    """The numbers of a team, as the screens name them."""
    return {
        "members": goal.team_size,
        "tasks": goal.tasks_per_session,
        "rounds": goal.planning_rounds,
        "session_tokens": goal.session_budget,
        "task_tokens": goal.task_token_cap,
    }


def _tool_label(name: str) -> str:
    """``tool_label``; a connected service's tool by the service's own name for it, and the service."""
    identity = mcp_tool_identity(name)
    return tool_label(name) if identity is None else f"{identity.remote_tool} on {identity.server_name}"


def standing(views: Sequence[TaskView], asked: Collection[tuple[Any, Any]] = ()) -> list[dict[str, Any]]:
    """What each task's state alone does not say, in their order: ``pending``, the tasks one that waits still waits
    for; ``blocked_by``, the task that ended without its work (None: it could not start for another reason);
    ``dropped`` by the lead; ``replaced_by``, the newest usable redo of one that is dropped or never started; and
    ``asked``, whether the owner has a request to start it (``asked``: the number and text hash of each)."""
    history = review_flow.TaskHistory(views)
    out = []
    for view in views:
        task = view.task
        dropped = review_flow.dropped(task)
        over = dropped or (task.run_id is None and task.not_started != WAITING)
        redo = history.newest_usable(task.n) if over else None
        out.append(
            {
                "pending": waits_on(views, task.after)[1] if task.not_started == WAITING else [],
                "blocked_by": never_done(views, task.after) if task.not_started == BLOCKED else None,
                "dropped": dropped,
                "replaced_by": None if redo is None else redo.task.n,
                "asked": task.run_id is None and (task.n, task.text_hash) in asked,
            }
        )
    return out


def _task(view: TaskView, files: list[str], gone: bool) -> dict[str, Any]:
    task, run = view.task, view.run
    partial = view.partial_cap
    return {
        "n": task.n,
        "member": task.member,
        "side": task.side,
        "title": task.title,
        "brief": task.brief,
        "done_when": task.done_when,
        "model": task.model,
        "role": task.persona_name,
        "tools": list(task.tools),
        "tool_labels": [_tool_label(name) for name in task.tools],
        "inputs": [item["path"] for item in task.inputs],
        "continues": task.continues_n,
        "state": "partial_cap" if partial else view.state,
        "not_started": task.not_started,
        "after": list(task.after),
        "check_rounds": task.check_rounds,
        "tokens": view.spent,
        "token_cap": task.token_cap,
        **({"extended_to": task.extended_to, "extensions": task.extensions} if task.extensions else {}),
        **({"partial_report": run.result} if partial and task.brief != team_log.CLEARED else {}),
        "lost_runs": task.lost_runs,
        "run_id": None if task.run_id is None else str(task.run_id),
        "started_at": None if run is None or run.started_at is None else run.started_at.isoformat(),
        "completed_at": None if run is None or run.completed_at is None else run.completed_at.isoformat(),
        "created_at": task.created_at.isoformat(),
        "files": files,
        "files_gone": gone,
        "cleared": task.brief == team_log.CLEARED,
    }


def _message(row: TeamMessage, numbers: dict[UUID, int]) -> dict[str, Any]:
    return {
        "id": row.id,
        "at": row.at.isoformat(),
        "sender": row.sender,
        "recipient": row.recipient,
        "kind": row.kind,
        "body": row.body,
        "cleared": row.body_cleared_at is not None,
        "task": None if row.task_id is None else numbers.get(row.task_id),
        "files": list(row.files),
    }


async def _task_rows(s: AsyncSession, row: GoalSession, views: Sequence[TaskView], settings: Any) -> list[dict]:
    """The tasks with the files they wrote; ``files_gone`` for one whose report named files and whose folder has none
    now."""

    def walk() -> list[list[str]]:
        folder = settings.workspace_dir
        return [[] if v.task.run_id is None else task_files(folder, v.task.root_id, v.task.n) for v in views]

    files = await asyncio.to_thread(walk)
    named = await s.execute(
        select(TeamMessage.task_id).where(
            TeamMessage.agent_id == row.agent_id,
            TeamMessage.goal_id == row.goal_id,
            TeamMessage.session_id == row.id,
            TeamMessage.kind == "report",
            func.jsonb_array_length(TeamMessage.files) > 0,
        )
    )
    had = set(named.scalars())
    requests = await s.scalars(
        select(IntentionProposal.arguments).where(
            IntentionProposal.agent_id == row.agent_id,
            IntentionProposal.root_id == row.root_id,
            IntentionProposal.tool == continuation.TASK_START,
            IntentionProposal.state == continuation.PROPOSAL_PENDING,
        )
    )
    more = standing(views, {(asks.get("task"), asks.get("text_hash")) for asks in requests})
    return [
        {**_task(v, mine, not mine and v.task.id in had), **stands}
        for v, mine, stands in zip(views, files, more, strict=True)
    ]


async def _phase(s: AsyncSession, row: GoalSession, views: Sequence[TaskView], first: Subtask | None) -> str:
    """What the coordinator of a session does now: an ended session's does nothing; else it decides, waits for a
    task's result, waits for the owner, or its session is starting (its first task, which runs no model)."""
    if row.ended_at is not None:
        return ENDED
    states: set[str] = set()
    if row.root_id is not None:
        found = await s.execute(
            select(Intention.state).where(
                Intention.agent_id == row.agent_id,
                Intention.root_id == row.root_id,
                Intention.wake_policy != intentions.WAKE_CONTAINER,
                Intention.state.in_(continuation.OPEN_STATES),
            )
        )
        states = set(found.scalars())
    if continuation.STATE_DECIDING in states:
        return DECIDING
    if any(view.open for view in views):
        return RESULTS
    if continuation.STATE_AWAITING_OWNER in states:
        return OWNER
    if first is not None and first.status in ("pending", "running"):
        return PLANNING
    return BETWEEN


async def _session(
    s: AsyncSession, row: GoalSession, views: Sequence[TaskView], settings: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(session, coordinator)`` of the answer."""
    now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
    spent = turns = 0
    decisions: list[dict[str, Any]] = []
    if row.root_id is not None:
        spent = (await spend.session_spent(s, row.agent_id, [row.root_id])).get(row.root_id, 0)
        turns = (await continuation.root_limits(s, row.agent_id, row.root_id, settings=settings)).turns
        arrivals = await s.execute(
            select(IntentionArrival.created_at, IntentionArrival.decision)
            .where(IntentionArrival.agent_id == row.agent_id, IntentionArrival.root_id == row.root_id)
            .order_by(IntentionArrival.n)
            .limit(DECISIONS_MAX)
        )
        decisions = [{"at": a.created_at.isoformat(), "decision": a.decision} for a in arrivals]
    query = select(Subtask).where(Subtask.agent_id == row.agent_id, Subtask.id == row.first_subtask_id)
    first = (await s.execute(query)).scalar_one_or_none()
    session = {
        "n": row.n,
        "started_at": row.started_at.isoformat(),
        "ended_at": _iso(row.ended_at),
        "outcome": row.outcome,
        "tokens": spent,
        "reserved": sum(view.reserved(now) for view in views),
        "turns": turns,
    }
    coordinator = {
        "model": (first and first.model) or override(settings, "team_lead", settings.model),
        "phase": await _phase(s, row, views, first),
        "planning_started_at": None if first is None else _iso(first.started_at),
        "planning_completed_at": None if first is None else _iso(first.completed_at),
        "decisions": decisions,
    }
    return session, coordinator


async def latest_sessions(
    s: AsyncSession, agent_id: str, goal_ids: Collection[UUID]
) -> dict[UUID, tuple[GoalSession, int]]:
    """Per goal its latest session that was started with a team, and how many members that session named."""
    latest = (
        select(GoalSession.id)
        .where(GoalSession.agent_id == agent_id, GoalSession.team.is_(True), GoalSession.goal_id.in_(list(goal_ids)))
        .order_by(GoalSession.goal_id, GoalSession.n.desc())
        .distinct(GoalSession.goal_id)
    )
    members = (
        select(func.count(func.distinct(func.lower(TeamTask.member))))
        .where(
            TeamTask.agent_id == agent_id,
            TeamTask.session_id == GoalSession.id,
            TeamTask.run_id.is_not(None),
        )
        .scalar_subquery()
    )
    rows = await s.execute(select(GoalSession, members).where(GoalSession.id.in_(latest)))
    return {row.goal_id: (row, int(count)) for row, count in rows}


def session_line(found: tuple[GoalSession, int] | None) -> dict[str, Any] | None:
    """A goal's latest session as the list of teams shows it."""
    if found is None:
        return None
    row, members = found
    return {
        "n": row.n,
        "started_at": row.started_at.isoformat(),
        "ended_at": _iso(row.ended_at),
        "members": members,
    }


async def read_team(
    s: AsyncSession,
    agent_id: str,
    goal: Goal,
    *,
    settings: Any,
    session_n: int | None = None,
    after: int = 0,
    only: bool = False,
) -> dict[str, Any] | None:
    """The session ``session_n`` of ``goal`` (None: the open one, else the latest) that was started with a team. None
    for a number that names no such session; ``session`` is None while there is none yet. ``only``: the log's lines
    alone, for the pages of a long one; the tasks and the session are not read."""
    of_goal = (GoalSession.agent_id == agent_id, GoalSession.goal_id == goal.id, GoalSession.team.is_(True))
    known = select(GoalSession.n, GoalSession.ended_at).where(*of_goal).order_by(GoalSession.n)
    sessions = (await s.execute(known)).all()
    numbers = [n for n, _ended in sessions]
    out: dict[str, Any] = {
        "team": goal.team,
        "limits": limits_of(goal),
        "sessions": numbers,
        "open_session": next((n for n, ended in sessions if ended is None), None),
        "off": goal_team.off(settings),
        "check": settings.brief_check_mode,
        "session": None,
        "coordinator": None,
        "tasks": [],
        "messages": [],
    }
    if session_n is not None and session_n not in numbers:
        return None
    query = select(GoalSession).where(*of_goal)
    if session_n is not None:
        query = query.where(GoalSession.n == session_n)
    query = query.order_by(GoalSession.ended_at.is_(None).desc(), GoalSession.n.desc()).limit(1)
    row = (await s.execute(query)).scalar_one_or_none()
    if row is None:
        return out
    lines = await s.execute(
        select(TeamMessage)
        .where(
            TeamMessage.agent_id == agent_id,
            TeamMessage.goal_id == row.goal_id,
            TeamMessage.session_id == row.id,
            TeamMessage.id > after,
        )
        .order_by(TeamMessage.id)
        .limit(MESSAGES_MAX)
    )
    found = list(lines.scalars())
    numbers_of = dict((await s.execute(select(TeamTask.id, TeamTask.n).where(TeamTask.session_id == row.id))).all())
    out["messages"] = [_message(line, numbers_of) for line in found]
    if only:
        return out
    views = await tasks_of(s, agent_id, row.id)
    out["session"], out["coordinator"] = await _session(s, row, views, settings)
    out["tasks"] = await _task_rows(s, row, views, settings)
    return out


def cursor(raw: str | None) -> int | None:
    """A non-negative whole number of the query, 0 for none; None for anything else."""
    if raw is None:
        return 0
    return int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 18 else None
