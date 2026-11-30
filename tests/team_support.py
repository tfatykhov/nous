"""Shared builders of the tests of a goal's team: a goal world (``goals_support.world``) whose settings allow teams."""

from __future__ import annotations

from types import SimpleNamespace

from goals_support import active, started, world

from nous.storage.models import Goal, GoalSession, Intention


def teams_on(settings) -> None:
    settings._coordinator_mode = "on"
    settings._worker_options_mode = "on"


async def team_world(runner_env, *steps, **settings) -> SimpleNamespace:
    """``goals_support.world`` with teams on."""
    w = await world(runner_env, *steps, **{"subtask_hardening_enabled": True, **settings})
    w.env.settings.model = "claude-main"  # not the background model
    teams_on(w.env.settings)
    return w


async def team_session(w: SimpleNamespace, **over) -> tuple[Goal, Intention, GoalSession]:
    """An active goal with a team, and its started session: the goal, the session's root and the session row."""
    goal = await active(w, team=True, **over)
    root, row = await started(w, goal)
    return goal, root, row
