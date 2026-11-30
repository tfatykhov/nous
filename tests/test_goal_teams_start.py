"""A goal with a team: made only while teams are on, held while they are off, and its session says it is a team's."""

from __future__ import annotations

import pytest
from f099_support import env_factory, runner_env  # noqa: F401  (fixtures)
from goal_routes_support import make_env
from goals_support import active, reset_goal_report_channel, session_row, started, world  # noqa: F401
from sqlalchemy import select
from team_support import team_session, team_world, teams_on

from nous.api.goal_routes import CreateGoal
from nous.config import Settings
from nous.goals import team
from nous.goals.commands import CommandsRequest, confirm_sentence
from nous.goals.store import GoalRefused
from nous.storage.models import Goal, GoalSession

pytestmark = pytest.mark.postgres_only


def test_no_setting_and_no_entry_turns_teams_on():
    from nous.autonomy.registry import entry_by_key

    assert "coordinator_mode" not in Settings.model_fields and entry_by_key("coordinator_mode") is None
    settings = Settings(_env_file=None, agent_id="a")
    assert settings.coordinator_mode == "off" and team.off(settings) == team.OFF


def test_a_team_needs_roles_and_tool_lists():
    settings = Settings(_env_file=None, agent_id="a", subtask_hardening_enabled=True)
    settings._coordinator_mode = "on"
    assert team.off(settings) == team.ROLES_OFF
    settings._worker_options_mode = "on"
    assert team.off(settings) is None
    settings.subtask_hardening_enabled = False
    assert team.off(settings) == team.ROLES_OFF


async def test_a_goal_gets_a_team_only_while_teams_are_on_and_never_with_any_command(runner_env):  # noqa: F811
    w = await world(runner_env, subtask_hardening_enabled=True)
    with pytest.raises(GoalRefused, match="Teams are off"):
        await active(w, team=True)
    teams_on(w.env.settings)
    with pytest.raises(GoalRefused):
        await active(w, team=True, proposed_by="agent")
    goal = await active(w, team=True)
    assert goal.team and {name: getattr(goal, name) for name in team.STARTING} == team.STARTING
    assert goal.mix_private_web is False
    with pytest.raises(GoalRefused, match="team"):
        await active(w, team=True, commands=CommandsRequest(1, confirm_sentence(1)))


async def test_the_session_of_a_goal_with_a_team_is_a_teams_and_another_goals_is_not(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, _root, row = await team_session(w)
    assert row.team is True
    plain = await active(w, title="No team")
    assert plain.team is False and plain.team_size is None
    _root, other = await started(w, plain)
    assert other.team is False


@pytest.mark.parametrize(
    ("name", "value", "held"),
    [("_coordinator_mode", "off", "team_off"), ("_worker_options_mode", "off", "team_roles_off")],
)
async def test_a_start_is_held_while_teams_are_off_and_is_never_a_session_without_one(
    runner_env,  # noqa: F811
    name,
    value,
    held,
):
    w = await team_world(runner_env)
    goal = await active(w, team=True)
    setattr(w.env.settings, name, value)
    result = await w.driver._start_session(goal.id, trigger="run_now")
    assert result.root_id is None and result.held == held
    async with w.db.session() as s:
        assert (await s.execute(select(GoalSession).where(GoalSession.goal_id == goal.id))).first() is None
    teams_on(w.env.settings)
    assert (await w.driver._start_session(goal.id, trigger="run_now")).root_id is not None


async def test_an_open_teams_session_stays_one_when_teams_are_switched_off(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, _root, row = await team_session(w)
    w.env.settings._coordinator_mode = "off"
    await w.driver.tick()
    assert (await session_row(w, row.id)).team is True


async def test_a_goal_with_a_team_cannot_be_allowed_to_run_any_command(runner_env):  # noqa: F811
    w = await team_world(runner_env, goal_commands_enabled=True)
    w.env.settings.goal_commands_enabled = True
    goal = await active(w, team=True)
    with pytest.raises(GoalRefused, match="team"):
        await w.store.allow_commands(goal.id, CommandsRequest(1, confirm_sentence(1)), actor="owner", proof="owner")


def test_the_route_takes_a_team_and_nothing_about_one_member_reading_both_sides():
    assert CreateGoal(title="t", objective="o", done_when="d").team is False
    assert "mix_private_web" not in CreateGoal.model_fields


async def test_a_team_asked_for_over_the_route_is_refused_while_teams_are_off_and_made_while_on(db):
    env = make_env(db)
    body = {"title": "t", "objective": "o", "done_when": "d", "team": True}
    answer = await env.call("POST", "/goals", json=body)
    assert answer.status_code == 409 and answer.json() == {"error": team.OFF}
    async with db.session() as s:
        assert (await s.execute(select(Goal).where(Goal.agent_id == env.settings.agent_id))).first() is None
    env.settings.subtask_hardening_enabled = True
    teams_on(env.settings)
    answer = await env.call("POST", "/goals", json=body)
    assert answer.status_code == 201
    async with db.session() as s:
        goal = (await s.execute(select(Goal).where(Goal.agent_id == env.settings.agent_id))).scalar_one()
    assert goal.team is True
    assert (await env.call("POST", "/goals", json={**body, "mix_private_web": True})).status_code == 400
