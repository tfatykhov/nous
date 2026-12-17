"""A goal's team reserves private repositories of its own (``goal_plan(new_repository=...)``), which the relay makes at
their first use: when it is offered, what a reservation writes, and every rule asked again under the goal's lock."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import active, goal_row, journal, reset_goal_report_channel, set_goal, started  # noqa: F401
from test_goal_teams_assign import world
from test_sandbox_settings import folders, ready  # noqa: F401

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
    await set_goal(w, w.goal, sandbox_repositories=["o/old"], sandbox_merge=["o/old"])  # left from an earlier grant
    assert not (await plan(new_repository="site"))[1]
    row = await goal_row(w, w.goal)
    assert row.sandbox is False  # it stays a grant of standing access, which the owner can still take back
    async with w.db.session() as s:
        allowed = await sandbox.allowed(s, w.agent, w.env.settings)
    # Only what its team made, with the home network closed (gate.json).
    assert allowed[f"g{w.goal.short_id}"] == GoalSandbox(True, False, (SITE,), (SITE,))
    assert allowed[f"g{w.goal.short_id}"].made == (SITE,)  # what relay.json version 4 is written from
    w.env.settings._goal_resource_mode = "off"
    async with w.db.session() as s:
        assert f"g{w.goal.short_id}" not in await sandbox.allowed(s, w.agent, w.env.settings)
    assert sandbox.goal_refusal(w.env.settings, await goal_row(w, w.goal)) is not None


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
    assert not error and "already reserved" not in text and "the owner removed it" in text
    assert (await goal_row(w, w.goal)).sandbox_repositories == []
    assert "1 more" in (await plan(new_repository="next"))[0]


async def test_a_solo_session_is_not_offered_it(runner_env, tmp_path, login):  # noqa: F811
    w = await made_world(runner_env, tmp_path)
    solo = await active(w, title="Solo")
    root, _row = await started(w, solo)
    assert not offered((await w.chain.turn_context(root.id)).tools["goal_plan"][0])


async def test_turning_it_off_stops_new_ones_only(runner_env, tmp_path, login, folders):  # noqa: F811
    w = await made_world(runner_env, tmp_path)
    _, plan = await plan_of(w)
    assert not (await plan(new_repository="site"))[1]
    w.env.settings._team_repositories_mode = "off"
    await set_goal(w, w.goal, sandbox_make=False, sandbox_repositories=["Nous-Bot/Site"], sandbox_merge=[])
    assert "does not let" in (await plan(new_repository="next"))[0]
    ready(folders)

    async def goals():
        async with w.db.session() as s:
            return await sandbox.allowed(s, w.agent, w.env.settings)

    await sandbox_files.SandboxFiles(w.env.settings, goals).sync()
    told = json.loads((folders.conf / "relay.json").read_text(encoding="ascii"))
    # Still named as made, as the owner spells it now: the relay never hands over an existing repository of that name.
    assert (told["v"], told["made"]) == (4, {f"g{w.goal.short_id}": ["Nous-Bot/Site"]})


async def test_an_edit_of_a_standing_goal_is_confirmed_as_a_grant_of_its_own(runner_env, tmp_path, login):  # noqa: F811
    from nous.goals.store import SandboxAsks

    w = await world(runner_env, tmp_path)
    w.env.settings._box_mode = "on"
    w.env.settings._goal_resource_mode = "on"
    await set_goal(w, w.goal, standing_resources=True)
    _, plan = await plan_of(w)
    await set_goal(w, w.goal, sandbox_repositories=["o/old"])  # left from an earlier grant, not shown
    assert not (await plan(new_repository="site"))[1]
    await set_goal(w, w.goal, sandbox_repositories=["o/old", "Nous-Bot/Site"], sandbox_merge=["Nous-Bot/Site"])
    row = await goal_row(w, w.goal)
    shown = sandbox.effective(w.env.settings, row)
    assert shown == GoalSandbox(True, False, ("Nous-Bot/Site",), ("Nous-Bot/Site",))  # made, in any spelling
    stored = GoalSandbox.of(row)
    for edit in (replace(shown, make=False), replace(shown, merge=())):  # even an edit that takes something away
        with pytest.raises(SandboxAsks) as asked:
            await w.store.change_sandbox(w.goal.id, edit, was=shown, actor="owner")
        assert "any command" in str(asked.value) and "Nous-Bot/Site" in str(asked.value)
        assert GoalSandbox.of(await goal_row(w, w.goal)) == stored and not (await goal_row(w, w.goal)).sandbox
    await w.store.change_sandbox(w.goal.id, replace(shown, make=False), was=shown, actor="owner", confirm=True)
    row = await goal_row(w, w.goal)
    assert (row.sandbox, row.sandbox_repositories, row.sandbox_make) == (True, ["Nous-Bot/Site"], False)
    said = [r.text for r in await journal(w, w.goal, "state")]
    assert said[-1] == (
        "Sandbox: its team may use it, home network closed, repository o/old removed, its team may not make "
        "repositories."
    )


async def test_team_status_offers_making_only_when_goal_plan_does(runner_env, tmp_path, login, monkeypatch):  # noqa: F811
    from nous import team_task

    monkeypatch.setattr(team_task, "box_ready", lambda: True)
    w = await made_world(runner_env, tmp_path)

    async def status(hint: bool = False):
        turn = await w.chain.turn_context(w.root.id)
        said = offered(turn.tools["goal_plan"][0]), (await turn.tools["team_status"][1]())[0]
        return (*said, turn.tools["task_assign"][0]["description"]) if hint else said

    may, said = await status()
    assert may and "The team may make 3 more repositories (goal_plan new_repository)." in said
    # Offered: reserve a repository first, and no word of delivering code as files.
    assert "first reserve one with goal_plan new_repository (sent alone)" in said and "check its answer" in said
    assert "deliver code as files" not in said
    await set_goal(w, w.goal, sandbox_repositories=["o/a"], sandbox_merge=["o/a"])
    may, said = await status()
    assert "This goal's sandbox: repositories o/a; may merge in o/a." in said
    assert "use a listed one where it suits; else reserve one alone and check its answer." in said
    assert "first reserve one" not in said
    await set_goal(w, w.goal, sandbox_repositories=[], sandbox_merge=[])
    login.value = None  # the relay has not said its account
    may, said, hint = await status(hint=True)
    assert not may and "goal_plan new_repository" not in said and "This goal's sandbox" in said
    assert "This goal's sandbox has no repository: deliver code as files in a task's out/ folder." in said
    # The assignment hint the same turn reads defers to that and does not ask for a repository it cannot have.
    assert "Follow team_status for code." in hint
    assert "If neither is available, deliver files in the task's out/ folder." in hint
    assert "not code" not in hint and "not for delivering code" not in said


async def test_only_a_coordinators_goal_note_asks_it_to_name_its_own_choices(runner_env, tmp_path):  # noqa: F811
    from nous.goals import tools as goal_tools

    w = await made_world(runner_env, tmp_path)
    schema = (await w.chain.turn_context(w.root.id)).tools["goal_note"][0]
    assert goal_tools.TEAM_DONE_CHECK in schema["description"] and "rounding" in schema["description"]  # then the
    # review's order, when the owner's team review is on
    assert goal_tools.TEAM_DONE_CHECK not in goal_tools.GOAL_NOTE_SCHEMA["description"]  # a goal without a team's


async def test_the_documented_rollback_takes_made_names_off_the_lists(runner_env, tmp_path, login):  # noqa: F811
    import re
    from pathlib import Path

    from sqlalchemy import text

    root = Path(__file__).parents[1]
    doc = (root / "docs/reference/sandbox.md").read_text(encoding="utf-8")
    statements = re.findall(r"```sql\n\s*(UPDATE brain\.goals.*?)```", doc, re.S)
    migration = (root / "sql/migrations/148_goal_made_repositories.sql").read_text(encoding="utf-8")
    header = "\n".join(line.removeprefix("-- ") for line in migration.splitlines() if line.startswith("-- "))
    assert len(statements) == 2  # step 1, every goal's switch to no; step 2, the made names off the lists
    for statement in statements:
        assert " ".join(statement.split()).rstrip(";") in " ".join(header.split())  # the same in both places
    w = await made_world(runner_env, tmp_path)
    _, plan = await plan_of(w)
    await set_goal(w, w.goal, sandbox_repositories=["o/a", "o/b"], sandbox_merge=["o/b"])
    assert not (await plan(new_repository="site"))[1]
    listed = ["o/a", "Nous-Bot/Site", "o/b"]  # the owner listed it again in another spelling
    await set_goal(w, w.goal, sandbox_repositories=listed, sandbox_merge=["o/b", "Nous-Bot/Site"])
    async with w.db.session() as s:
        for statement in statements:
            await s.execute(text(statement))
        await s.commit()
    row = await goal_row(w, w.goal)
    assert (row.sandbox_repositories, row.sandbox_merge, row.sandbox_made) == (["o/a", "o/b"], ["o/b"], [SITE])
    assert row.sandbox_make is False


async def test_following_a_team_tab_that_says_yes_is_confirmed(runner_env, tmp_path):  # noqa: F811
    from nous.goals.store import SandboxAsks

    w = await made_world(runner_env, tmp_path)
    await set_goal(w, w.goal, sandbox_make=False)
    was = GoalSandbox.of(await goal_row(w, w.goal))
    follows = GoalSandbox(True, True, (), (), None)
    with pytest.raises(SandboxAsks, match="3 private repositories"):
        await w.store.change_sandbox(w.goal.id, follows, was=was, actor="owner")
    w.env.settings._team_repositories_mode = "off"
    await w.store.change_sandbox(w.goal.id, follows, was=was, actor="owner")  # the Team tab says no: nothing to ask
    assert (await goal_row(w, w.goal)).sandbox_make is None
