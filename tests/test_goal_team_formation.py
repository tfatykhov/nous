"""Standing owner authorization can promote a new eligible goal only between sessions."""

import asyncio

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goal_routes_support import make_env
from goals_support import (
    active,
    first_result,
    goal_row,
    journal,
    reset_goal_report_channel,  # noqa: F401
    session_row,
    set_goal,
    started,
)  # noqa: F401
from sqlalchemy import update
from team_support import team_world, teams_on

from nous.storage.models import Intention

pytestmark = pytest.mark.postgres_only


async def test_fixed_team_choice_and_preexisting_goals_do_not_become_eligible(db):
    env = make_env(db, subtask_hardening_enabled=True)
    teams_on(env.settings)
    body = {"title": "Report", "objective": "Create a report", "done_when": "Complete"}
    old = (await env.call("POST", "/goals", json=body)).json()
    env.settings._team_formation_mode = "on"
    assert "team_formation" not in (await env.call("GET", f"/goals/{old['id']}")).json()
    for team in (False, True):
        fixed = await env.call("POST", "/goals", json=body | {"team": team})
        assert fixed.status_code == 201 and "team_formation" not in fixed.json()
    default = await env.call("POST", "/goals", json=body)
    assert default.status_code == 201 and default.json()["team_formation"] == {"state": "eligible"}


@pytest.mark.parametrize("disable", [None, "_team_formation_mode", "_coordinator_mode", "_worker_options_mode"])
async def test_request_runs_at_next_normal_boundary_and_rechecks_owner_settings(runner_env, disable, tmp_path):  # noqa: F811
    w = await team_world(runner_env, workspace_dir=str(tmp_path), background_model="claude-background")
    w.env.settings._team_formation_mode = "on"
    goal = await active(w)
    root, row = await started(w, goal)
    turn = await w.chain.turn_context(root.id)
    schema, plan = turn.tools["goal_plan"]
    assert "request_team" in schema["input_schema"]["properties"] and "task_assign" not in turn.tools
    assert (await plan(request_team="   "))[1]
    assert (await plan(steps=[{"text": "Write"}], request_team="Split work"))[1]
    assert all(
        not error for _, error in await asyncio.gather(*(plan(request_team="Split independent work") for _ in range(2)))
    )
    requested = await goal_row(w, goal)
    assert not requested.team and requested.team_formation == "requested"
    assert sum("Requested a team" in item.text for item in await journal(w, goal, "plan")) == 1
    assert (await w.driver._start_session(goal.id, trigger="run_now")).held == "open_session"
    if disable is not None:
        setattr(w.env.settings, disable, "off")
    await first_result(w, root)
    async with w.db.session() as s:
        await s.execute(
            update(Intention).where(Intention.root_id == root.id).values(state="closed", close_reason="resolved")
        )
        await s.commit()
    assert await w.driver.close_finished() == 1
    assert (await plan(request_team="Stale call from a closed session"))[1]
    attempts = await asyncio.gather(*(w.driver.start_session(goal.id, trigger="run_now") for _ in range(2)))
    assert sum(x is not None for x in attempts) == 1
    new = await goal_row(w, goal)
    sessions = await w.store.sessions(goal.id)
    assert (await session_row(w, row.id)).team is False
    assert new.team is (disable is None) and sessions[-1].team == new.team
    assert new.team_formation == ("eligible" if disable else "formed")
    assert new.total_budget == goal.total_budget and new.day_budget == goal.day_budget
    assert not new.mix_private_web and not new.sandbox
    assert (new.team_size == w.env.settings.team_size_default) is new.team
    assert sum("Formed a team" in item.text for item in await journal(w, goal, "state")) == int(new.team)
    if new.team:
        turn = await w.chain.turn_context(sessions[-1].root_id)
        _, assign = turn.tools["task_assign"]
        for role, title in (("Editor", "Draft a summary"), ("Reviewer", "Check the original notes")):
            text, error = await assign(
                member=role, title=title, brief=title, done_when="Notes are ready", tools=["read_file", "write_file"]
            )
            assert not error, text
        entries = await journal(w, goal, "state")
        assert any("Assigned task 1 to Editor" in entry.text for entry in entries)
        assert any("Assigned task 2 to Reviewer" in entry.text for entry in entries)


@pytest.mark.parametrize(
    "change",
    [
        {"state": "paused", "pause_reason": "owner"},
        {"mode": "commands", "mode_hours": 1},
        {"mix_private_web": True},
    ],
)
async def test_open_turn_cannot_stage_formation_after_goal_changes(runner_env, change):  # noqa: F811
    w = await team_world(runner_env)
    w.env.settings._team_formation_mode = "on"
    goal = await active(w)
    root, _ = await started(w, goal)
    _, plan = (await w.chain.turn_context(root.id)).tools["goal_plan"]
    await set_goal(w, goal, **change)
    text, error = await plan(request_team="Divide the work")
    assert error and "cannot request a team" in text
    assert (await goal_row(w, goal)).team_formation == "eligible"
    assert (
        "request_team" not in (await w.chain.turn_context(root.id)).tools["goal_plan"][0]["input_schema"]["properties"]
    )
