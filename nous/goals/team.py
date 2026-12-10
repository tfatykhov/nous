"""A goal worked on with a team: when one may start, and what a team's chain is held to.

A goal can start with a team or form one at a later session under the owner's standing policy.
A session is a team's when its row says so
(``brain.goal_sessions.team``), written when it starts and never changed, so a session that is open keeps what it is
whatever the owner's switch says later. A goal without a team, and a session that is not a team's, take no path of this
module.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nous import worker_options
from nous.brain.continuation import ChainLimits
from nous.storage.models import Goal, GoalSession, TeamTask

# What a new goal with a team starts with: the columns of brain.goals (migration 127 holds their ranges), and the
# owner's setting of each.
_STARTING: dict[str, str] = {
    "team_size": "team_size_default",
    "tasks_per_session": "team_tasks_default",
    "planning_rounds": "team_rounds_default",
    "session_budget": "team_session_budget_default",
    "task_token_cap": "team_task_cap_default",
}

OFF = "Teams are off."
ROLES_OFF = "Roles and tool lists for tasks are off, and a team needs them."
NO_COMMANDS = "A goal with a team cannot be allowed to run any command."


def starting(settings: Any) -> dict[str, int]:
    """The team's numbers of a goal made now."""
    return {column: int(getattr(settings, key)) for column, key in _STARTING.items()}


def off(settings: Any) -> str | None:
    """Why no team may start now, or None."""
    if getattr(settings, "coordinator_mode", "off") != "on":
        return OFF
    if not worker_options.usable(settings):
        return ROLES_OFF
    return None


def held(settings: Any) -> str | None:
    """Why a start of a goal with a team is held now, as a key of the driver's ``HELD_WORDS``, or None."""
    why = off(settings)
    return None if why is None else "team_off" if why == OFF else "team_roles_off"


def formation_on(settings: Any) -> bool:
    return getattr(settings, "team_formation_mode", "off") == "on" and off(settings) is None


def can_form(goal: Goal, settings: Any) -> bool:
    return (
        goal.team_formation in ("eligible", "requested")
        and goal.state == "active"
        and not goal.team
        and goal.mode == "contained"
        and not goal.mix_private_web  # no sandbox clause: migrations 128 and 138 keep an eligible goal's off
        and goal.pending_request not in ("stop", "cancel")
        and formation_on(settings)
    )


async def online_runs(session: AsyncSession, agent_id: str, goal_id: UUID) -> frozenset[UUID]:
    """The runs, begun or not, of the goal's tasks whose tools send things out, in any of its sessions. From the first
    on, what the goal's coordinator reads (a report, a file, a note, the journal) can come from outside."""
    rows = await session.execute(
        select(TeamTask.run_id).where(
            TeamTask.agent_id == agent_id,
            TeamTask.goal_id == goal_id,
            TeamTask.side == "out",
            TeamTask.run_id.is_not(None),
        )
    )
    return frozenset(rows.scalars())


async def chain_limits(session: AsyncSession, agent_id: str, root_ids: Iterable[UUID]) -> dict[UUID, ChainLimits]:
    """The planning rounds and the tokens of a session, as its goal has them, for each of ``root_ids`` that is the root
    of a session started with a team (``continuation.set_chain_limits``). One read."""
    rows = await session.execute(
        select(GoalSession.root_id, Goal.planning_rounds, Goal.session_budget)
        .join(Goal, Goal.id == GoalSession.goal_id)
        .where(GoalSession.agent_id == agent_id, GoalSession.team.is_(True), GoalSession.root_id.in_(list(root_ids)))
    )
    return {row.root_id: ChainLimits(turns=row.planning_rounds, tokens=row.session_budget) for row in rows}
