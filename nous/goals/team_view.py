"""What the owner sees of a goal's team (``GET /goals/{ref}/team``): one session, its tasks as they stand now, its
numbers and the log's lines after a cursor, read in one transaction."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nous.goals import spend
from nous.goals.team_work import TaskView, tasks_of
from nous.storage.models import Goal, GoalSession, TeamMessage

MESSAGES_MAX = 200


def _task(view: TaskView) -> dict[str, Any]:
    task, run = view.task, view.run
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
        "inputs": [item["path"] for item in task.inputs],
        "continues": task.continues_n,
        "state": view.state,
        "not_started": task.not_started,
        "check_rounds": task.check_rounds,
        "tokens": view.spent,
        "token_cap": task.token_cap,
        "lost_runs": task.lost_runs,
        "run_id": None if task.run_id is None else str(task.run_id),
        "started_at": None if run is None or run.started_at is None else run.started_at.isoformat(),
        "completed_at": None if run is None or run.completed_at is None else run.completed_at.isoformat(),
        "created_at": task.created_at.isoformat(),
    }


def _message(row: TeamMessage) -> dict[str, Any]:
    return {
        "id": row.id,
        "at": row.at.isoformat(),
        "sender": row.sender,
        "recipient": row.recipient,
        "kind": row.kind,
        "body": row.body,
        "cleared": row.body_cleared_at is not None,
    }


async def read_team(
    s: AsyncSession, agent_id: str, goal: Goal, *, session_n: int | None = None, after: int = 0
) -> dict[str, Any] | None:
    """The session ``session_n`` of ``goal`` (None: the open one, else the latest) that was started with a team. None
    for a number that names no such session; ``session`` is None while there is none yet."""
    of_goal = (GoalSession.agent_id == agent_id, GoalSession.goal_id == goal.id, GoalSession.team.is_(True))
    numbers = list((await s.execute(select(GoalSession.n).where(*of_goal).order_by(GoalSession.n))).scalars())
    out: dict[str, Any] = {
        "team": goal.team,
        "limits": {
            "members": goal.team_size,
            "tasks": goal.tasks_per_session,
            "rounds": goal.planning_rounds,
            "session_tokens": goal.session_budget,
            "task_tokens": goal.task_token_cap,
        },
        "sessions": numbers,
        "session": None,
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
    now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
    views = await tasks_of(s, agent_id, row.id)
    spent = (await spend.session_spent(s, agent_id, [row.root_id])).get(row.root_id, 0) if row.root_id else 0
    lines = await s.execute(
        select(TeamMessage)
        .where(TeamMessage.agent_id == agent_id, TeamMessage.session_id == row.id, TeamMessage.id > after)
        .order_by(TeamMessage.id)
        .limit(MESSAGES_MAX)
    )
    out["session"] = {
        "n": row.n,
        "started_at": row.started_at.isoformat(),
        "ended_at": None if row.ended_at is None else row.ended_at.isoformat(),
        "outcome": row.outcome,
        "tokens": spent,
        "reserved": sum(view.reserved(now) for view in views),
    }
    out["tasks"] = [_task(view) for view in views]
    out["messages"] = [_message(line) for line in lines.scalars()]
    return out


def cursor(raw: str | None) -> int | None:
    """A non-negative whole number of the query, 0 for none; None for anything else."""
    if raw is None:
        return 0
    return int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 18 else None
