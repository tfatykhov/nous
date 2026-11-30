"""A goal worked on with a team: when one may start, and what a team's chain is held to.

A goal is made with a team or without one (``brain.goals.team``). A session is a team's when its row says so
(``brain.goal_sessions.team``), written when it starts and never changed, so a session that is open keeps what it is
whatever the owner's switch says later. A goal without a team, and a session that is not a team's, take no path of this
module.
"""

from __future__ import annotations

from typing import Any

from nous import worker_options

# What a new goal with a team starts with: the columns of brain.goals (migration 127 holds their ranges).
STARTING: dict[str, int] = {
    "team_size": 3,
    "tasks_per_session": 8,
    "planning_rounds": 12,
    "session_budget": 1_000_000,
    "task_token_cap": 150_000,
}

OFF = "Teams are off."
ROLES_OFF = "Roles and tool lists for tasks are off, and a team needs them."
NO_COMMANDS = "A goal with a team cannot be allowed to run any command."


def off(settings: Any) -> str | None:
    """Why no team may start now, or None."""
    if getattr(settings, "coordinator_mode", "off") != "on":
        return OFF
    if not worker_options.usable(settings):
        return ROLES_OFF
    return None
