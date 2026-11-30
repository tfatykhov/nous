"""Shared builders of the tests of a goal's team: a goal world (``goals_support.world``) whose settings allow teams."""

from __future__ import annotations

from types import SimpleNamespace

from goals_support import active, started, world

from nous.storage.models import Goal, GoalSession, Intention, TeamTask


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


def team_task(w: SimpleNamespace, goal: Goal, row: GoalSession, run_id, n: int, **over) -> TeamTask:
    """A task row of ``row``'s session with the run ``run_id``: of a member that can go online, unless ``over`` says."""
    values = {
        "agent_id": w.agent,
        "goal_id": goal.id,
        "session_id": row.id,
        "root_id": row.root_id,
        "n": n,
        "assign_key": f"1:{n}",
        "member": "Researcher 1",
        "side": "out",
        "title": "t",
        "brief": "b",
        "done_when": "d",
        "model": "claude-x",
        "tools": ["web_search"],
        "token_cap": 1000,
        "text_hash": "h",
        "run_id": run_id,
        **over,
    }
    return TeamTask(**values)
