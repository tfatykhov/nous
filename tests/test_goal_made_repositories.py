"""A goal's team reserves private repositories of its own (``goal_plan(new_repository=...)``), which the relay makes at
their first use: when it is offered, what a reservation writes, and every rule asked again under the goal's lock."""

from __future__ import annotations

import asyncio

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import active, goal_row, journal, reset_goal_report_channel, set_goal, started  # noqa: F401
from test_goal_teams_assign import world

from nous.autonomy import sandbox, sandbox_files
from nous.autonomy.sandbox import GoalSandbox

pytestmark = pytest.mark.postgres_only
SITE = "nous-bot/site"


@pytest.fixture
def login(monkeypatch):
    """The account the relay's status says: ``login.value``, None while it says none."""
    told = type("Login", (), {"value": "nous-bot"})()
    monkeypatch.setattr(sandbox_files, "relay_login", lambda parts: told.value)
    return told


async def made_world(runner_env, tmp_path):  # noqa: F811
    """A goal with a team and the sandbox, in its open session."""
    w = await world(runner_env, tmp_path)
    w.env.settings._box_mode = "on"
    await set_goal(w, w.goal, sandbox=True)
    return w


async def plan_of(w):
    """``(schema, executor)`` of goal_plan for a turn of the session that starts now."""
    return (await w.chain.turn_context(w.root.id)).tools["goal_plan"]


def offered(schema) -> bool:
    return "new_repository" in schema["input_schema"]["properties"]


async def test_a_reservation_adds_it_to_the_three_lists_and_the_journal(runner_env, tmp_path, login):  # noqa: F811
    w = await made_world(runner_env, tmp_path)
    schema, plan = await plan_of(w)
    assert offered(schema) and "new_repository" in schema["description"] and schema["input_schema"]["required"] == []
    text, error = await plan(new_repository="site")
    assert not error and SITE in text and "2 more" in text and f"nous-box/g{w.goal.short_id}/" in text
    row = await goal_row(w, w.goal)
    assert (row.sandbox_repositories, row.sandbox_merge, row.sandbox_made) == ([SITE], [SITE], [SITE])
    assert (row.sandbox, row.sandbox_home) == (True, True)  # the owner's own grant is left as it is
    said = [r.text for r in await journal(w, w.goal, "state")]
    assert said[-1] == f"The team reserved the private repository {SITE}."
    assert (await plan(steps=[{"text": "x"}], new_repository="more"))[1]  # it is sent alone


async def test_a_standing_formed_team_gets_the_sandbox_with_the_home_network_closed(runner_env, tmp_path, login):  # noqa: F811
    w = await world(runner_env, tmp_path)
    w.env.settings._box_mode = "on"
    w.env.settings._goal_resource_mode = "on"
    await set_goal(w, w.goal, standing_resources=True)
    assert sandbox.effective(w.env.settings, await goal_row(w, w.goal)) == GoalSandbox(True, False, ())
    _, plan = await plan_of(w)
    assert not (await plan(new_repository="site"))[1]
    row = await goal_row(w, w.goal)
    assert (row.sandbox, row.sandbox_home) == (True, False)
    async with w.db.session() as s:
        allowed = await sandbox.allowed(s, w.agent, w.env.settings)
    assert allowed[f"g{w.goal.short_id}"] == GoalSandbox(True, False, (SITE,), (SITE,))  # gate.json: home closed
    assert allowed[f"g{w.goal.short_id}"].made == (SITE,)  # what relay.json version 4 is written from


async def test_a_fourth_is_refused_and_no_longer_offered(runner_env, tmp_path, login):  # noqa: F811
    w = await made_world(runner_env, tmp_path)
    _, plan = await plan_of(w)
    for name in ("a", "b", "c"):
        assert not (await plan(new_repository=name))[1]
    text, error = await plan(new_repository="d")
    assert error and "made 3 repositories" in text
    assert not offered((await plan_of(w))[0])
    assert len((await goal_row(w, w.goal)).sandbox_made) == 3


async def test_each_rule_is_asked_again_at_the_call(runner_env, tmp_path, login):  # noqa: F811
    w = await made_world(runner_env, tmp_path)
    _, plan = await plan_of(w)
    w.env.settings._team_repositories_mode = "off"
    assert "does not let" in (await plan(new_repository="site"))[0]
    assert not offered((await plan_of(w))[0])
    await set_goal(w, w.goal, sandbox_make=True)  # the goal's own word comes first
    assert offered((await plan_of(w))[0])
    w.env.settings._team_repositories_mode = "on"
    await set_goal(w, w.goal, sandbox_make=False)
    assert "does not let" in (await plan(new_repository="site"))[0]
    await set_goal(w, w.goal, sandbox_make=None, state="paused", pause_reason="owner")
    assert "cannot use the sandbox" in (await plan(new_repository="site"))[0]
    await set_goal(w, w.goal, state="active", pause_reason=None)
    login.value = None
    assert not offered((await plan_of(w))[0])
    assert "account" in (await plan(new_repository="site"))[0]
    assert (await goal_row(w, w.goal)).sandbox_made == []


async def test_the_same_name_twice_is_one_reservation(runner_env, tmp_path, login):  # noqa: F811
    w = await made_world(runner_env, tmp_path)
    _, plan = await plan_of(w)
    answers = await asyncio.gather(plan(new_repository="site"), plan(new_repository="site"))
    assert [error for _, error in answers] == [False, False]
    assert sum("already reserved" in text for text, _ in answers) == 1
    assert (await goal_row(w, w.goal)).sandbox_made == [SITE]


async def test_a_name_of_another_form_or_already_listed_is_refused(runner_env, tmp_path, login):  # noqa: F811
    w = await made_world(runner_env, tmp_path)
    _, plan = await plan_of(w)
    for bad in ("", "../x", "A", "a/b", "a" * 41, 5):
        text, error = await plan(new_repository=bad)
        assert error and "lowercase" in text, bad
    other = await active(w, title="Other")
    await set_goal(w, other, sandbox_repositories=["Nous-Bot/Taken"])
    text, error = await plan(new_repository="taken")  # never a repository the owner listed, in any spelling
    assert error and "already in a goal's list" in text
    login.value = "tfatykhov"
    text, error = await plan(new_repository="nous")
    assert error and sandbox.OWN_REPOSITORY in text
    assert (await goal_row(w, w.goal)).sandbox_made == []


async def test_a_made_one_the_owner_removed_still_counts(runner_env, tmp_path, login):  # noqa: F811
    w = await made_world(runner_env, tmp_path)
    _, plan = await plan_of(w)
    assert not (await plan(new_repository="site"))[1]
    row = await goal_row(w, w.goal)
    await w.store.change_sandbox(w.goal.id, GoalSandbox(True), was=GoalSandbox.of(row), actor="owner")
    row = await goal_row(w, w.goal)
    assert (row.sandbox_repositories, row.sandbox_made) == ([], [SITE])
    text, error = await plan(new_repository="site")
    assert not error and "already reserved" in text and (await goal_row(w, w.goal)).sandbox_repositories == []
    assert "1 more" in (await plan(new_repository="next"))[0]


async def test_a_solo_session_is_not_offered_it(runner_env, tmp_path, login):  # noqa: F811
    w = await made_world(runner_env, tmp_path)
    solo = await active(w, title="Solo")
    root, _row = await started(w, solo)
    assert not offered((await w.chain.turn_context(root.id)).tools["goal_plan"][0])
