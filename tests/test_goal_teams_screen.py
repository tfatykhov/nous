"""What the Teams screen and the Goals screen read of goals with a team: the list, one session, why a session does not
start, and the place a session that only waits for the owner leaves free. Each answer names the fields of the
dashboard's types, field by field."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from f099_support import claim, commit_ask, env_factory, make_child, runner_env, set_intention, stage  # noqa: F401
from goal_routes_support import OWNER, make_env, send
from goals_support import active, first_result, reset_goal_report_channel, set_goal, started  # noqa: F401
from sqlalchemy import delete, update
from starlette.applications import Starlette
from team_support import team_task
from test_goal_teams_log import copy, end_run
from test_goal_teams_route import message, read
from test_goal_teams_work import run_row, world

from nous.api.goal_routes import build_goal_routes
from nous.api.owner_guard import OwnerGuard
from nous.goals import team as goal_team
from nous.goals.driver import HELD_WORDS
from nous.goals.team_log import CLEARED
from nous.storage.models import GoalSession, Subtask, TeamTask

pytestmark = pytest.mark.postgres_only

ROOT = Path(__file__).resolve().parents[1]


def fields(source: str, name: str) -> set[str]:
    """The field names of an interface of the dashboard, its own ones (not what it extends)."""
    body = re.search(rf"export interface {name}(?: extends [^{{]*)? \{{\n(.*?)\n\}}", source, re.S).group(1)
    return set(re.findall(r"^  (\w+)\??:", re.sub(r"/\*.*?\*/", "", body, flags=re.S), re.M))


def teams_source() -> str:
    return (ROOT / "dashboard-app/src/lib/teams.ts").read_text(encoding="utf-8").replace("\r\n", "\n")


def goals_source() -> str:
    return (ROOT / "dashboard-app/src/lib/goals.ts").read_text(encoding="utf-8").replace("\r\n", "\n")


def app(w, driver=None):
    """The goal routes over ``w``'s agent."""
    guard = OwnerGuard(make_env(w.db).settings)
    routes = build_goal_routes(database=w.db, settings=w.env.settings, goals=w.store, guard=guard, driver=driver)
    return Starlette(routes=routes)


async def get(w, path, **over):
    answer = await send(app(w, **over), "GET", path, headers=OWNER)
    assert answer.status_code == 200, answer.text
    return answer.json()


# ---- both sides of each answer -------------------------------------------------------------------------------------


async def test_the_list_and_one_session_have_exactly_the_fields_the_screen_reads(runner_env):  # noqa: F811
    w = await world(runner_env)
    await run_row(w, w.root)
    async with w.db.session() as s:
        s.add(message(w, "one"))
        await s.commit()
    source, goals = teams_source(), goals_source()
    listed = await get(w, "/teams")
    assert set(listed) == fields(source, "TeamList")
    [row] = listed["teams"]
    assert set(row) == fields(source, "TeamRow") | fields(goals, "GoalRow")
    assert set(row["latest"]) == fields(source, "LatestSession")
    team = await get(w, f"/goals/{w.goal.id}/team")
    assert set(team) == fields(source, "TeamAnswer")
    assert set(team["limits"]) == fields(goals, "TeamLimits")
    assert set(team["session"]) == fields(source, "TeamSession")
    assert set(team["coordinator"]) == fields(source, "Coordinator")
    optional = {"extended_to", "extensions", "partial_report"}
    assert set(team["tasks"][0]) == fields(source, "TeamTask") - optional
    assert set(team["messages"][0]) == fields(source, "TeamMessage")
    await first_result(w, w.root)
    await commit_ask(w.env, await claim(w.env, w.root.id))
    [decision] = (await get(w, f"/goals/{w.goal.id}/team"))["coordinator"]["decisions"]
    assert set(decision) == fields(source, "Decision") and decision["decision"] == "ask"


async def test_an_extended_task_shows_the_partial_report_and_effective_cap(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, _ = await run_row(w, w.root, token_cap=100_000, extended_to=150_000, extensions=1)
    await end_run(
        w, run, status="failed", final_outcome="incomplete_no_terminal", result="Check STATUS.md",
        metadata_={"partial_cap": True, "synthesized": True},
    )
    [task] = (await get(w, f"/goals/{w.goal.id}/team"))["tasks"]
    assert set(task) == fields(teams_source(), "TeamTask")
    assert (task["state"], task["partial_report"]) == ("partial_cap", "Check STATUS.md")
    assert (task["token_cap"], task["extended_to"], task["extensions"]) == (100_000, 150_000, 1)


async def test_a_goals_row_detail_and_options_have_the_fields_the_goals_screen_reads(runner_env):  # noqa: F811
    w = await world(runner_env)
    goals = goals_source()
    detail = await get(w, f"/goals/{w.goal.id}")
    [row] = (await get(w, "/goals"))["goals"]
    only_teams = {"team", "team_held"}
    assert set(row) == fields(goals, "GoalRow") and only_teams < set(row)
    assert set(detail) <= fields(goals, "GoalRow") | fields(goals, "GoalDetail")
    assert detail["team_limits"] == (await get(w, f"/goals/{w.goal.id}/team"))["limits"]
    plain = await active(w, title="No team")
    without = await get(w, f"/goals/{plain.id}")
    assert set(detail) - set(without) == only_teams | {"team_limits", "sandbox"}
    options = await get(w, "/goals/options")
    assert set(options["team"]) == fields(goals, "TeamOptions") - {"delivery_available", "formation_available"}
    w.env.settings.telegram_chat_id = "-123"
    w.env.settings._team_formation_mode = "on"
    configured = (await get(w, "/goals/options"))["team"]
    assert set(configured) == fields(goals, "TeamOptions")
    assert configured["delivery_available"] and configured["formation_available"]
    assert options["team"]["limits"] == detail["team_limits"] and options["team"]["off"] is None
    w.env.settings._worker_options_mode = "off"
    assert (await get(w, "/goals/options"))["team"]["off"] == goal_team.ROLES_OFF
    w.env.settings._coordinator_mode = "off"
    assert "team" not in await get(w, "/goals/options")


def test_the_team_tab_shows_the_numbers_of_teams_and_no_other_limit():
    from nous.autonomy.registry import LIMITS

    source = (ROOT / "dashboard-app/src/lib/autonomy_settings.ts").read_text(encoding="utf-8")
    listed = re.search(r"export const TEAM_LIMIT_KEYS[^=]*= \[(.*?)\];", source, re.S).group(1)
    teams = {limit.key for limit in LIMITS if limit.key.startswith("team_")} | {"brief_checks_per_day"}
    assert set(re.findall(r"'(\w+)'", listed)) == teams and len(teams) == 10


def test_the_screen_knows_every_state_phase_kind_and_check():
    from nous.goals import team_view, team_work
    from nous.storage.models import TeamMessage

    source = teams_source()

    def keys(name: str) -> set[str]:
        body = re.search(rf"export const {name}[^=]*= \{{(.*?)\n\}};", source, re.S).group(1)
        return {quoted or bare for quoted, bare in re.findall(r"^  (?:'([^']+)'|(\w+)):", body, re.M)}

    states = {"NOT_STARTED", "QUEUED", "WORKING", "DONE", "COULD_NOT", "FAILED", "CANCELLED"}
    assert keys("TASK_WORDS") == {getattr(team_work, name) for name in states} | {"partial_cap"}
    phases = {"PLANNING", "DECIDING", "OWNER", "RESULTS", "BETWEEN", "ENDED"}
    assert keys("PHASE_WORDS") == {getattr(team_view, name) for name in phases}
    check = next(str(c.sqltext) for c in TeamMessage.__table__.constraints if c.name == "team_messages_kind_check")
    kinds = re.search(r"export type Kind = ([^;]*);", source).group(1)
    assert set(re.findall(r"'(\w+)'", kinds)) == set(re.findall(r"'(\w+)'", check))
    assert re.search(rf"export const CLEARED = '{re.escape(CLEARED)}'", source)
    assert re.search(rf"export const TEAMS_OFF = '{re.escape(goal_team.OFF)}'", source)


# ---- the list ------------------------------------------------------------------------------------------------------


async def test_the_list_holds_the_goals_with_a_team_the_newest_first(runner_env):  # noqa: F811
    w = await world(runner_env)
    await run_row(w, w.root, n=1)
    async with w.db.session() as s:  # a second member, and a task that never started: its member is none yet
        s.add(team_task(w, w.goal, w.row, uuid.uuid4(), 2, member="Writer"))
        s.add(team_task(w, w.goal, w.row, uuid.uuid4(), 5, member="writer"))  # the same seat
        s.add(team_task(w, w.goal, w.row, None, 3, member="Checker", not_started="found", check_rounds=1))
        s.add(team_task(w, w.goal, w.row, uuid.uuid4(), 4, member="Writer", agent_id="other"))
        old = datetime.now(UTC) - timedelta(days=2)
        base = {"agent_id": w.agent, "goal_id": w.goal.id, "trigger": "timer", "started_at": old, "ended_at": old}
        s.add(GoalSession(**base, n=90, first_subtask_id=uuid.uuid4(), outcome="no_step", team=False))
        s.add(GoalSession(**base, n=w.row.n + 40, first_subtask_id=uuid.uuid4(), outcome="no_step", team=True))
        await s.commit()
    newer = await active(w, team=True, title="Newer")
    await active(w, title="No team")
    listed = await get(w, "/teams")
    assert listed["total"] == 2 and listed["off"] is None
    first, second = listed["teams"]
    assert (first["id"], first["latest"]) == (str(newer.id), None)
    assert (second["latest"]["n"], second["latest"]["members"]) == (w.row.n + 40, 0)
    async with w.db.session() as s:
        await s.execute(delete(GoalSession).where(GoalSession.goal_id == w.goal.id, GoalSession.n == w.row.n + 40))
        await s.commit()
    second = (await get(w, "/teams"))["teams"][1]
    assert (second["latest"]["n"], second["latest"]["members"], second["latest"]["ended_at"]) == (w.row.n, 2, None)
    assert second["open_session"] == w.row.n and second["team"] is True


async def test_the_list_says_who_waits_for_the_owner_and_nothing_is_read_with_goals_off(runner_env, db):  # noqa: F811
    w = await world(runner_env)
    await first_result(w, w.root)
    got = await claim(w.env, w.root.id)
    await stage(w.env, got)
    await commit_ask(w.env, got)
    [row] = (await get(w, "/teams"))["teams"]
    assert row["awaiting_count"] == 1
    [request] = (await get(w, f"/goals/{w.goal.id}"))["awaiting"]["proposals"]
    assert set(request) == fields(goals_source(), "AwaitingProposal") - {"line", "words", "can_allow_goal"}
    assert (request["tool"], request["label"]) == ("send_email", "Send mail")
    off = make_env(db, enabled=False)
    assert (await off.call("GET", "/teams")).json() == {"enabled": False, "teams": []}
    assert (await send(off.app, "GET", "/teams")).status_code == 403


async def test_a_list_that_cannot_be_read_says_so(runner_env, monkeypatch):  # noqa: F811
    from nous.goals import team_view

    w = await world(runner_env)

    async def broken(*_args):
        raise RuntimeError("something private")

    monkeypatch.setattr(team_view, "latest_sessions", broken)
    failed = await send(app(w), "GET", "/teams", headers=OWNER)
    assert failed.status_code == 500 and "private" not in failed.text


# ---- one session ---------------------------------------------------------------------------------------------------


async def test_the_files_a_task_wrote_and_the_ones_that_are_gone(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env)
    w.env.settings.workspace_dir = str(tmp_path)
    run, task = await run_row(w, w.root, n=1)
    folder = tmp_path / "intentions" / str(w.root.id) / "tasks" / "1"
    (folder / "inputs").mkdir(parents=True)
    (folder / "inputs" / "input-1").write_text("x")
    assert [(t["files"], t["files_gone"]) for t in (await read(w))["tasks"]] == [([], False)]
    (folder / "notes.md").write_text("x")
    await end_run(w, run, result="Done.")
    await copy(w)
    got = await read(w)
    assert [(t["files"], t["files_gone"]) for t in got["tasks"]] == [(["notes.md"], False)]
    [report] = [m for m in got["messages"] if m["kind"] == "report"]
    assert (report["files"], report["task"]) == (["notes.md"], 1)
    (folder / "notes.md").unlink()
    run, _task = await run_row(w, w.root, n=2)  # its report names no file: none of it is gone
    await end_run(w, run, result="Nothing to write.")
    await copy(w)
    assert [(t["files"], t["files_gone"]) for t in (await read(w))["tasks"]] == [([], True), ([], False)]


async def test_the_tools_by_their_labels_and_a_cleared_text(runner_env):  # noqa: F811
    w = await world(runner_env)
    _run, task = await run_row(w, w.root, tools=["web_search", "no_such_tool"])
    [shown] = (await read(w))["tasks"]
    assert shown["tool_labels"] == ["Search the web", "no_such_tool"] and shown["cleared"] is False
    async with w.db.session() as s:
        await s.execute(update(TeamTask).where(TeamTask.id == task.id).values(brief=CLEARED, done_when=CLEARED))
        await s.commit()
    assert (await read(w))["tasks"][0]["cleared"] is True


async def test_what_the_coordinator_does_now(runner_env):  # noqa: F811
    w = await world(runner_env)

    async def phase():
        return (await read(w))["coordinator"]["phase"]

    assert await phase() == "planning"
    await first_result(w, w.root)
    assert await phase() == "between"
    got = await claim(w.env, w.root.id)
    assert await phase() == "deciding"
    await commit_ask(w.env, got)
    assert await phase() == "owner"
    _run, _task = await run_row(w, w.root, status="pending")
    assert await phase() == "results"
    async with w.db.session() as s:
        await s.execute(
            update(GoalSession).where(GoalSession.id == w.row.id).values(ended_at=datetime.now(UTC), outcome="asked")
        )
        await s.commit()
    got = await read(w)
    assert got["coordinator"]["phase"] == "ended" and got["coordinator"]["model"] == w.env.settings.model
    assert got["session"]["turns"] == 1 and got["open_session"] is None


async def test_when_the_first_task_planned(runner_env):  # noqa: F811
    w = await world(runner_env)
    at = datetime(2026, 11, 30, 9, tzinfo=UTC)
    async with w.db.session() as s:
        await s.execute(
            update(Subtask)
            .where(Subtask.id == uuid.UUID(w.root.source_id))
            .values(started_at=at, completed_at=at + timedelta(minutes=3))
        )
        await s.commit()
    coordinator = (await read(w))["coordinator"]
    assert coordinator["planning_started_at"] == at.isoformat()
    assert coordinator["planning_completed_at"] == (at + timedelta(minutes=3)).isoformat()
    assert coordinator["decisions"] == []


async def test_the_lines_alone_and_never_another_sessions(runner_env):  # noqa: F811
    w = await world(runner_env)
    _run, task = await run_row(w, w.root)
    ended = datetime.now(UTC)
    base = {"agent_id": w.agent, "goal_id": w.goal.id, "trigger": "timer", "started_at": ended, "ended_at": ended}
    other = GoalSession(**base, n=8, first_subtask_id=uuid.uuid4(), outcome="no_step", team=True)
    async with w.db.session() as s:
        s.add(other)
        await s.flush()
        line = message(w, "mine")
        line.task_id = task.id
        s.add_all([line, message(w, "theirs", body="another session's", row=other)])
        await s.commit()
    got = await get(w, f"/goals/{w.goal.id}/team")
    assert [m["body"] for m in got["messages"]] == ["text"] and got["tasks"]
    only = await get(w, f"/goals/{w.goal.id}/team?only=messages")
    assert (only["messages"], only["tasks"], only["session"]) == (got["messages"], [], None)
    assert only["messages"][0]["task"] == 1
    assert [m["body"] for m in (await get(w, f"/goals/{w.goal.id}/team?session=8"))["messages"]] == [
        "another session's"
    ]


async def test_a_hold_that_cannot_be_read_leaves_the_rest_of_the_answer(runner_env):  # noqa: F811
    w = await world(runner_env)
    goal = await active(w, team=True, title="Due")

    class Broken:
        async def held_now(self, _goal_id):
            raise RuntimeError("no")

    got = await get(w, f"/goals/{goal.id}/team", driver=Broken())
    assert got["held"] is None and got["team"] is True


# ---- why a session does not start ----------------------------------------------------------------------------------


async def held(w, goal, **over):
    return (await get(w, f"/goals/{goal.id}/team", **over))["held"]


@pytest.mark.parametrize(
    ("name", "words", "key"),
    [
        ("_coordinator_mode", goal_team.OFF, "team_off"),
        ("_worker_options_mode", goal_team.ROLES_OFF, "team_roles_off"),
    ],
)
async def test_a_goal_with_a_team_says_that_none_may_start(runner_env, name, words, key):  # noqa: F811
    w = await world(runner_env)
    waiting = await active(w, team=True, title="Waiting")
    plain = await active(w, title="No team")
    setattr(w.env.settings, name, "off")
    rows = {row["id"]: row for row in (await get(w, "/goals"))["goals"]}
    assert rows[str(waiting.id)]["team_held"] == HELD_WORDS[key] and await held(w, waiting) == words
    assert await held(w, w.goal) is None  # its session is open
    assert "team_held" not in rows[str(plain.id)] and await held(w, plain) is None
    assert (await get(w, f"/goals/{w.goal.id}/team"))["off"] == words
    await set_goal(w, waiting, state="paused", pause_reason="owner", next_wake_at=None)
    assert await held(w, waiting) is None


async def test_any_other_hold_of_a_due_session_is_said_in_its_words(runner_env):  # noqa: F811
    w = await world(runner_env)
    goal = await active(w, team=True, title="Due")
    assert await held(w, goal) is None  # no driver: nothing is asked
    assert await held(w, goal, driver=w.driver) is None
    w.env.settings.goals_max_active_sessions = 1
    assert await held(w, goal, driver=w.driver) == HELD_WORDS["sessions"]
    assert await held(w, w.goal, driver=w.driver) is None
    await set_goal(w, goal, next_wake_at=datetime.now(UTC) + timedelta(hours=1))
    assert await held(w, goal, driver=w.driver) is None  # not due: it says when it is
    w.env.settings.goals_max_active_sessions = 5
    await set_goal(w, goal, next_wake_at=datetime.now(UTC))
    root, row = await started(w, goal)
    async with w.db.session() as s:
        ended = datetime.now(UTC)
        await s.execute(update(GoalSession).where(GoalSession.id == row.id).values(ended_at=ended, outcome="no_step"))
        await s.commit()
    await set_goal(w, goal, next_wake_at=datetime.now(UTC))
    assert await held(w, goal, driver=w.driver) == HELD_WORDS["open_work"]


# ---- the place of a session that waits -----------------------------------------------------------------------------


async def waiting_session(w, goal_kind: dict):
    """A goal's started session whose decision turn asked the owner."""
    goal = await active(w, **goal_kind)
    root, row = await started(w, goal)
    await first_result(w, root)
    await commit_ask(w.env, await claim(w.env, root.id))
    return root, row


async def start_another(w):
    other = await active(w, title="Another")
    return (await w.driver._start_session(other.id, trigger="timer")).held


async def test_a_teams_session_that_only_waits_for_the_owner_holds_no_place(runner_env):  # noqa: F811
    w = await world(runner_env)
    await end_first(w)
    w.env.settings.goals_max_active_sessions = 1
    root, _row = await waiting_session(w, {"team": True, "title": "Asks"})
    assert await start_another(w) is None
    assert await start_another(w) == "sessions"  # the one that started does hold one


async def end_first(w) -> None:
    """The session of the fixture's own goal, ended, so a test counts its own."""
    async with w.db.session() as s:
        ended = datetime.now(UTC)
        await s.execute(update(GoalSession).where(GoalSession.id == w.row.id).values(ended_at=ended, outcome="no_step"))
        await s.commit()


async def test_a_session_without_a_team_that_waits_keeps_its_place(runner_env):  # noqa: F811
    w = await world(runner_env)
    await end_first(w)
    w.env.settings.goals_max_active_sessions = 1
    await waiting_session(w, {"title": "Asks"})
    assert await start_another(w) == "sessions"


async def test_a_teams_session_with_any_other_open_work_keeps_its_place(runner_env):  # noqa: F811
    w = await world(runner_env)
    await end_first(w)
    w.env.settings.goals_max_active_sessions = 1
    root, _row = await waiting_session(w, {"team": True, "title": "Asks"})
    child = await make_child(w.env, root)
    assert await start_another(w) == "sessions"
    await set_intention(w.env, child.id, state="closed", close_reason="resolved")
    assert await start_another(w) is None


async def test_a_teams_session_with_nothing_open_holds_its_place_until_it_is_closed(runner_env):  # noqa: F811
    w = await world(runner_env)
    w.env.settings.goals_max_active_sessions = 1
    await set_intention(w.env, w.root.id, state="closed", close_reason="resolved")
    assert await start_another(w) == "sessions"


async def test_a_teams_session_that_has_just_started_holds_its_place(runner_env):  # noqa: F811
    w = await world(runner_env)
    w.env.settings.goals_max_active_sessions = 1
    assert await start_another(w) == "sessions"


async def test_one_more_than_the_limit_may_run_after_the_answers_and_never_more(runner_env):  # noqa: F811
    """Three goals with a team under a limit of one: however many wait, one of them is left out of the count."""
    w = await world(runner_env)
    await end_first(w)
    w.env.settings.goals_max_active_sessions = 1
    roots = [(await waiting_session(w, {"team": True, "title": f"Asks {k}"}))[0] for k in (1, 2)]
    assert await start_another(w) == "sessions"  # two wait: one place is taken
    third = await active(w, team=True, title="Third")
    assert (await w.driver._start_session(third.id, trigger="timer")).held == "sessions"
    for root in roots:
        await set_intention(w.env, root.id, state="result_ready")
    assert await start_another(w) == "sessions"
    listed = (await get(w, "/teams"))["teams"]
    assert sorted(r["title"] for r in listed if r["open_session"] is not None) == ["Asks 1", "Asks 2"]
