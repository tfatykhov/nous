"""GET /goals/{ref}/team: the owner's view of one session of a team: its tasks as they stand, its numbers, its log."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goal_routes_support import FORBIDDEN, OWNER, PROXY, make_env, send
from goal_routes_support import active as active_goal
from goals_support import active, reset_goal_report_channel, started  # noqa: F401
from sqlalchemy import update
from starlette.applications import Starlette
from test_goal_teams_work import run_row, world

from nous.api.goal_routes import build_goal_routes
from nous.api.owner_guard import OwnerGuard
from nous.goals import team_view
from nous.storage.models import GoalSession, Subtask, TeamMessage

pytestmark = pytest.mark.postgres_only


def message(w, key, body="text", row=None, agent=None) -> TeamMessage:
    return TeamMessage(
        agent_id=agent or w.agent,
        goal_id=w.goal.id,
        session_id=(row or w.row).id,
        at=datetime.now(UTC),
        sender="Check",
        recipient="Coordinator",
        kind="check",
        body=body,
        source_key=key,
    )


async def read(w, **over):
    async with w.db.session() as s:
        return await team_view.read_team(s, w.agent, await w.store.get(w.goal.id), settings=w.env.settings, **over)


async def test_the_session_its_tasks_and_its_log(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, task = await run_row(w, w.root, inputs=[{"path": "a.md", "digest": "d"}])
    async with w.db.session() as s:
        s.add_all([message(w, "one"), message(w, "two"), message(w, "three", agent=f"other-{uuid.uuid4().hex[:8]}")])
        await s.execute(
            update(Subtask)
            .where(Subtask.id == run.id)
            .values(status="completed", final_outcome="completed", attempts=1, tokens_in=90, tokens_out=10)
        )
        await s.commit()
    got = await read(w)
    assert got["team"] is True and got["sessions"] == [w.row.n] and got["session"]["n"] == w.row.n
    assert got["limits"] == {
        "members": 5,
        "tasks": 12,
        "rounds": 12,
        "session_tokens": 2_000_000,
        "task_tokens": 300_000,
    }
    [shown] = got["tasks"]
    assert (shown["n"], shown["state"], shown["tokens"], shown["run_id"]) == (1, "done", 100, str(run.id))
    assert shown["brief"] == task.brief and shown["inputs"] == ["a.md"] and shown["not_started"] is None
    assert [m["body"] for m in got["messages"]] == ["text", "text"] and got["session"]["reserved"] == 0
    async with w.db.session() as s:  # another session's line is not in it
        ended = datetime.now(UTC) - timedelta(days=1)
        base = {"agent_id": w.agent, "goal_id": w.goal.id, "trigger": "timer", "first_subtask_id": uuid.uuid4()}
        row = GoalSession(**base, id=uuid.uuid4(), n=7, team=True, started_at=ended, ended_at=ended, outcome="no_step")
        s.add(row)
        await s.flush()
        s.add(message(w, "four", row=row))
        await s.commit()
    assert len((await read(w))["messages"]) == 2
    first = got["messages"][0]["id"]
    assert [m["id"] for m in (await read(w, after=first))["messages"]] == [got["messages"][1]["id"]]


async def test_which_session(runner_env):  # noqa: F811
    w = await world(runner_env)
    async with w.db.session() as s:
        base = {"agent_id": w.agent, "goal_id": w.goal.id, "trigger": "timer", "first_subtask_id": uuid.uuid4()}
        ended = datetime.now(UTC) - timedelta(days=1)
        s.add(GoalSession(**base, n=8, team=True, started_at=ended, ended_at=ended, outcome="no_step"))
        s.add(
            GoalSession(
                **{**base, "first_subtask_id": uuid.uuid4()},
                n=9,
                team=False,
                started_at=ended,
                ended_at=ended,
                outcome="no_step",
            )
        )
        await s.commit()
    got = await read(w)
    assert got["sessions"] == [w.row.n, 8] and got["session"]["n"] == w.row.n  # the open one
    assert (await read(w, session_n=8))["session"]["ended_at"] is not None
    assert await read(w, session_n=9) is None and await read(w, session_n=77) is None
    async with w.db.session() as s:
        await s.execute(
            update(GoalSession).where(GoalSession.id == w.row.id).values(ended_at=datetime.now(UTC), outcome="no_step")
        )
        await s.commit()
    assert (await read(w))["session"]["n"] == 8  # else the latest


async def test_a_goal_with_no_team_and_one_that_has_not_started(runner_env):  # noqa: F811
    w = await world(runner_env)
    w.goal = await active(w, title="No team")
    await started(w, w.goal)
    got = await read(w)
    assert (got["team"], got["sessions"], got["session"], got["tasks"], got["messages"]) == (False, [], None, [], [])


@pytest.mark.parametrize(
    ("raw", "number"), [(None, 0), ("0", 0), ("17", 17), ("-1", None), ("x", None), ("", None), ("9" * 19, None)]
)
def test_the_numbers_of_the_query(raw, number):
    assert team_view.cursor(raw) == number


# ---- the route -----------------------------------------------------------------------------------------------------


def app_of(w):
    guarded = make_env(w.db)  # the same guard, over this world's agent
    settings = w.env.settings.model_copy(update={})
    for name in ("owner_route_secret_sha256", "proxy_route_secret_sha256"):
        if hasattr(guarded.settings, name):
            object.__setattr__(settings, name, getattr(guarded.settings, name))
    routes = build_goal_routes(database=w.db, settings=settings, goals=w.store, guard=OwnerGuard(guarded.settings))
    return Starlette(routes=routes)


async def test_the_owner_reads_it_and_nobody_else_does(runner_env):  # noqa: F811
    w = await world(runner_env)
    await run_row(w, w.root)
    app, path = app_of(w), f"/goals/{w.goal.id}/team"
    for headers in (OWNER, PROXY):
        got = await send(app, "GET", path, headers=headers)
        assert got.status_code == 200 and got.json()["enabled"] is True and len(got.json()["tasks"]) == 1
    refused = await send(app, "GET", path)
    assert (refused.status_code, refused.json()) == (403, FORBIDDEN)


async def test_what_cannot_be_read_is_said(runner_env, monkeypatch):  # noqa: F811
    w = await world(runner_env)
    app, path = app_of(w), f"/goals/{w.goal.id}/team"
    for query, status in (("?after=x", 400), ("?session=-1", 400), ("?session=55", 404), (f"?session={w.row.n}", 200)):
        assert (await send(app, "GET", path + query, headers=OWNER)).status_code == status, query
    assert (await send(app, "GET", "/goals/G-0999/team", headers=OWNER)).status_code == 404
    other = await active_goal(make_env(w.db).store)  # another agent's goal
    assert (await send(app, "GET", f"/goals/{other.id}/team", headers=OWNER)).status_code == 404

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the database said something private")

    monkeypatch.setattr(team_view, "read_team", broken)
    failed = await send(app, "GET", path, headers=OWNER)
    assert failed.status_code == 500 and "private" not in failed.text


async def test_a_goal_says_whether_it_has_a_team_and_what_holds_its_start(runner_env):  # noqa: F811
    w = await world(runner_env)
    plain = await active(w, title="No team")
    app = app_of(w)

    async def shown() -> tuple:
        listed = (await send(app, "GET", "/goals", headers=OWNER)).json()["goals"]
        row = {g["id"]: (g["team"], g["team_held"]) if "team" in g else None for g in listed}
        detail = (await send(app, "GET", f"/goals/{w.goal.id}", headers=OWNER)).json()
        assert (detail["team"], detail["team_held"]) == row[str(w.goal.id)] and row[str(plain.id)] is None
        return row[str(w.goal.id)]

    assert await shown() == (True, None)
    w.env.settings._worker_options_mode = "off"
    app = app_of(w)
    assert await shown() == (True, "roles and tool lists for tasks are off")
    w.env.settings._coordinator_mode = "off"
    app = app_of(w)
    assert await shown() == (True, "teams are off")


async def test_owner_edits_team_limits_even_without_daily_pacing(runner_env):  # noqa: F811
    w = await world(runner_env)
    app, path = app_of(w), f"/goals/{w.goal.id}/sessions"
    for invalid in (
        {"tasks_per_session": 25},
        {"task_token_cap": 19_999},
        {"task_token_cap": True},
        {"planning_rounds": 41},
        {"session_budget": 5_000_001},
        {"session_budget": "4000000"},
    ):
        response = await send(app, "POST", path, headers=OWNER, json=invalid)
        assert response.status_code in (400, 409)
    response = await send(app, "POST", path, headers=OWNER, json={"tasks_per_session": 15, "task_token_cap": 123_456})
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["team_limits"]["tasks"] == 15 and detail["team_limits"]["task_tokens"] == 123_456
    assert "tokens per task" in detail["journal"][0]["text"]
    response = await send(app, "POST", path, headers=OWNER, json={"planning_rounds": 20, "session_budget": 4_000_000})
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["team_limits"]["rounds"] == 20 and detail["team_limits"]["session_tokens"] == 4_000_000
    assert "tokens per session 2000000 -> 4000000" in detail["journal"][0]["text"]
