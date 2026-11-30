"""The two limits of goals that may run any command, on the Limits and tools screen: how many at a time, for how long.
A change is what the store, the goal page, the create form's options and the limit's words use next, with no restart;
lowering either ends no goal and moves no end while the server runs; the start's reconciliation uses the owner's value
and waits until the saved settings have been read; the host's ceilings bound both; and only the owner's routes change
them."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
from goal_routes_support import OWNER, PROXY, active, draft, journal_rows, make_env, reread, send
from sqlalchemy import delete
from starlette.applications import Starlette
from test_goal_commands_allow import _allow, _refused
from test_goal_commands_routes import ON, _ask
from test_goal_commands_sweeper import _quiet_tick

from nous.api.autonomy_routes import build_autonomy_routes
from nous.api.owner_guard import OwnerGuard
from nous.autonomy import tool_guard
from nous.autonomy.registry import by_key
from nous.autonomy.store import AutonomyRefused, AutonomyStore
from nous.autonomy.tool_guard import ToolGuard
from nous.config import Settings
from nous.goals import commands as C
from nous.goals.driver import GoalDriver
from nous.goals.grants import GoalToolGrants
from nous.goals.modes import ModeSweeper
from nous.goals.store import GoalRefused
from nous.storage.models import AutonomySetting, AutonomySettingLog

ROOT = Path(__file__).resolve().parents[1]
GOALS, HOURS = "goal_commands_max_goals", "goal_commands_max_hours"
KEYS = (GOALS, HOURS)


@pytest.fixture
async def rig(db):
    """The goal routes of an agent with the mode on, and that agent's limits over the same settings."""
    agents: list[str] = []

    async def build(**over):
        env = make_env(db, **{**ON, **over})
        agents.append(env.settings.agent_id)
        limits = AutonomyStore(db, env.settings)
        await limits.load()
        assert limits.loaded
        return env, limits

    yield build
    async with db.session() as session:
        for model in (AutonomySetting, AutonomySettingLog):
            await session.execute(delete(model).where(model.agent_id.in_(agents)))
        await session.commit()


def _request(hours: int) -> C.CommandsRequest:
    return C.CommandsRequest(hours, C.confirm_sentence(hours))


async def _page(env, goal) -> dict:
    return (await env.call("GET", f"/goals/{goal.id}")).json()


# ---- the registry (no database) ---------------------------------------------------------------------------------


def test_the_bounds_are_the_settings_own():
    assert (by_key(HOURS).low, by_key(HOURS).high) == (1, C.HOURS_LIMIT)
    assert (by_key(GOALS).low, by_key(GOALS).high) == (1, 20)
    for key in KEYS:
        with pytest.raises(ValueError):
            Settings(_env_file=None, **{key: by_key(key).high + 1})


def test_the_words_say_when_a_change_applies_and_that_lowering_ends_no_goal():
    assert by_key(GOALS).label == "Goals that may run any command at a time"
    assert by_key(HOURS).label == "Longest time a goal may run any command"
    for key in KEYS:
        assert by_key(key).applies.startswith("At once") and "Lowering it ends no goal" in by_key(key).applies
        assert "only while the server allows running any command" in by_key(key).description
    assert "until Nous next restarts" in by_key(HOURS).applies and "a draft's hours are cut" in by_key(HOURS).applies


def test_only_the_limits_store_writes_a_limit_and_only_the_owners_routes_call_it():
    """No tool, handler or runner of the agent names the limits' table or the store's changes."""
    tables, changes, undoes = set(), set(), set()
    for path in (ROOT / "nous").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        where = path.relative_to(ROOT / "nous").as_posix()
        if re.search(r"\bAutonomySetting\b", source):
            tables.add(where)
        if re.search(r"\.(set_limit|clear_limit)\(", source):
            changes.add(where)
        if re.search(r"\bcurrent\.undo\(|\bstore\.undo\(|\bautonomy\.undo\(", source):
            undoes.add(where)
    assert tables == {"storage/models.py", "autonomy/store.py"}
    # The store calls them itself in undo, which only the owner's routes call.
    assert changes == {"api/autonomy_routes.py", "autonomy/store.py"}
    assert undoes == {"api/autonomy_routes.py"}


# ---- what a change reaches --------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_the_number_of_goals_is_what_the_store_and_the_page_use_next(rig):
    env, limits = await rig()
    first, second, third = [await active(env.store) for _ in range(3)]
    await _allow(env.store, first)
    await _refused(env.store, second, C.ONE_AT_A_TIME)
    assert (await _page(env, second))["commands"]["allow_blocked"] == C.ONE_AT_A_TIME
    await limits.set_limit(GOALS, 2, "owner")
    assert "commands" in (await _page(env, second))["actions"]
    await _allow(env.store, second)
    words = "Other goals may run any command already. At most 2 can at a time."
    await _refused(env.store, third, words)
    page = await _page(env, third)
    assert ("commands" in page["actions"], page["commands"]["allow_blocked"]) == (False, words)
    armed = await draft(env.store, commands=_request(5), proof="owner")
    with pytest.raises(GoalRefused, match=re.escape(words)):
        await env.store.approve(armed.id, actor="owner")


@pytest.mark.postgres_only
async def test_lowering_the_number_of_goals_ends_none_and_refuses_the_next(rig, db):
    env, limits = await rig(goal_commands_max_goals=2)
    first, second, third = [await active(env.store) for _ in range(3)]
    for goal in (first, second):
        await _allow(env.store, goal)
    before = [await reread(env.store, goal) for goal in (first, second)]
    rows = [len(await journal_rows(env.store, goal)) for goal in (first, second)]
    await limits.set_limit(GOALS, 1, "owner")
    await ModeSweeper(db, env.settings, env.store).expire()
    await ModeSweeper(db, env.settings, env.store).at_start()
    after = [await reread(env.store, goal) for goal in (first, second)]
    assert [(g.mode, g.mode_until) for g in after] == [(g.mode, g.mode_until) for g in before]
    assert [len(await journal_rows(env.store, goal)) for goal in (first, second)] == rows
    await _refused(env.store, third, C.ONE_AT_A_TIME)
    await env.store.return_to_contained(first.id, actor="owner")
    await _refused(env.store, third, C.ONE_AT_A_TIME)  # the second still holds the one place
    await limits.clear_limit(GOALS, "owner")
    assert (await _allow(env.store, third)).mode == "commands"


@pytest.mark.postgres_only
async def test_the_longest_time_is_what_the_forms_and_the_store_use_next(rig):
    env, limits = await rig()
    goal = await active(env.store, overrides={"deadline_days": 30})

    async def offered() -> int:
        return (await env.call("GET", "/goals/options")).json()["commands"]["max_hours"]

    assert await offered() == 24
    await _refused(env.store, goal, "Hours must be a whole number from 1 to 24.", _request(48))
    await limits.set_limit(HOURS, 48, "owner")
    assert await offered() == 48
    assert (await _allow(env.store, goal, _request(48))).mode_hours == 48
    await limits.set_limit(HOURS, 3, "owner")
    assert await offered() == 3
    body = {"title": "Ship", "objective": "Push", "done_when": "Pushed", "commands": _ask(4)}
    response = await env.call("POST", "/goals", json=body)
    assert (response.status_code, response.json()["error"]) == (409, "Hours must be a whole number from 1 to 3.")
    await limits.clear_limit(HOURS, "owner")
    assert await offered() == 24


@pytest.mark.postgres_only
async def test_a_drafts_hours_are_cut_to_the_longest_time_at_its_approval(rig):
    env, limits = await rig()
    goal = await draft(env.store, commands=_request(20), proof="owner")

    async def says() -> tuple[str, str]:
        commands = (await _page(env, goal))["commands"]
        return commands["says"], commands["approve"]

    approving = "Approving starts its time: this goal's tasks may then run any command for {}."
    assert await says() == ("Set: 20 hours from approval.", approving.format("20 hours"))
    await limits.set_limit(HOURS, 2, "owner")
    assert await says() == ("Set: 2 hours from approval.", approving.format("2 hours"))  # what approval will give
    await limits.set_limit(HOURS, 48, "owner")
    assert await says() == ("Set: 20 hours from approval.", approving.format("20 hours"))  # never more than was chosen
    await limits.set_limit(HOURS, 2, "owner")
    approved = await env.store.approve(goal.id, actor="owner")
    assert approved.mode_until == approved.approved_at + timedelta(hours=2)


@pytest.mark.postgres_only
async def test_lowering_the_longest_time_keeps_an_end_until_the_next_start(rig, db):
    env, limits = await rig()
    goal = await _allow(env.store, await active(env.store), _request(20))
    await limits.set_limit(HOURS, 2, "owner")
    sweeper = ModeSweeper(db, env.settings, env.store)
    assert await sweeper.expire() == 0
    assert (await reread(env.store, goal)).mode_until == goal.mode_until
    assert await sweeper.at_start() == 1
    moved = await reread(env.store, goal)
    assert moved.mode == "commands" and moved.mode_until < goal.mode_until - timedelta(hours=17)
    assert (await journal_rows(env.store, goal))[-1].evidence == ["mode:on", "why:clamped"]


@pytest.mark.postgres_only
async def test_a_start_keeps_an_end_within_the_owners_longer_time(rig, db):
    env, limits = await rig()
    await limits.set_limit(HOURS, 100, "owner")
    goal = await _allow(env.store, await active(env.store, overrides={"deadline_days": 30}), _request(90))
    # The next start: the host's value, then the saved ones, then the goal driver's reconciliation.
    again = make_env(db, **ON, agent=env.settings.agent_id)
    assert again.settings.goal_commands_max_hours == 24
    await AutonomyStore(db, again.settings).load()
    assert await ModeSweeper(db, again.settings, again.store).at_start() == 0
    assert (await reread(again.store, goal)).mode_until == goal.mode_until


@pytest.mark.postgres_only
async def test_a_start_that_could_not_read_the_saved_settings_moves_no_end_until_it_has(rig, db, monkeypatch):
    env, limits = await rig()
    await limits.set_limit(HOURS, 100, "owner")
    goal = await _allow(env.store, await active(env.store, overrides={"deadline_days": 30}), _request(90))
    again = make_env(db, **ON, agent=env.settings.agent_id)
    store = AutonomyStore(db, again.settings)
    store._apply([], [], loaded=False)  # as load() does when the read fails: the host's 24 hours, every tool held
    assert again.settings.goal_commands_max_hours == 24 and tool_guard.current().hold_all
    view = GoalToolGrants(db, again.settings, commands=True)
    view.hold_commands()
    _quiet_tick(monkeypatch)
    modes = ModeSweeper(db, again.settings, again.store)
    driver = GoalDriver(db, again.settings, None, again.store, None, tool_grants=view, modes=modes)
    await driver.start()
    await driver.tick()
    assert view.commands_held() and (await reread(again.store, goal)).mode_until == goal.mode_until
    await store.load()
    await driver.tick()
    await driver.stop()
    assert not view.commands_held() and (await reread(again.store, goal)).mode_until == goal.mode_until


@pytest.mark.postgres_only
async def test_with_the_mode_off_a_start_returns_every_goal_whether_or_not_the_settings_were_read(db, monkeypatch):
    env = make_env(db, **ON)
    goal = await _allow(env.store, await active(env.store))
    off = make_env(db, **{**ON, "goal_commands_enabled": False}, agent=env.settings.agent_id)
    tool_guard.install(ToolGuard(hold_all=True))
    _quiet_tick(monkeypatch)
    driver = GoalDriver(db, off.settings, None, off.store, None, modes=ModeSweeper(db, off.settings, off.store))
    await driver.start()
    await driver.stop()
    assert (await reread(off.store, goal)).mode == "contained"


# ---- who may change them, and the host's ceilings ---------------------------------------------------------------


@pytest.mark.postgres_only
@pytest.mark.parametrize("key", KEYS)
async def test_only_the_owners_proof_changes_them(rig, db, key):
    env, limits = await rig()
    app = Starlette(
        routes=build_autonomy_routes(
            database=db, settings=env.settings, store=limits, dispatcher=None, guard=OwnerGuard(env.settings)
        )
    )
    before, path = getattr(env.settings, key), f"/autonomy/limits/{key}"
    for headers in ({}, {"X-Nous-Owner-Secret": "another"}, {"X-Nous-Proxy-Secret": "another"}):
        for method in ("PUT", "DELETE"):
            response = await send(app, method, path, headers=headers, json={"value": 3} if method == "PUT" else {})
            assert response.status_code == 403, (method, headers)
    for body in ({"value": 3, "actor": "chain"}, {"value": 0}, {"value": by_key(key).high + 1}, {"value": "3"}, {}):
        assert (await send(app, "PUT", path, headers=OWNER, json=body)).status_code == 400, body
    assert getattr(env.settings, key) == before and key not in limits.owner
    for headers, value in ((OWNER, 3), (PROXY, 4)):
        answer = (await send(app, "PUT", path, headers=headers, json={"value": value})).json()
        assert answer["limit"]["value"] == value == getattr(env.settings, key)
        assert (answer["limit"]["source"], answer["limit"]["host_value"]) == ("owner", before)


@pytest.mark.postgres_only
async def test_the_hosts_ceilings_bound_both(rig):
    env, limits = await rig(goal_commands_max_hours=48, autonomy_ceilings=f"{GOALS}=2,{HOURS}=12")
    assert (env.settings.goal_commands_max_hours, limits.source(HOURS)) == (12, "clamped")
    for key, above in ((GOALS, 3), (HOURS, 13)):
        with pytest.raises(AutonomyRefused) as refused:
            await limits.set_limit(key, above, "owner")
        assert refused.value.status == 409 and "The server allows at most" in str(refused.value)
        await limits.set_limit(key, above - 1, "owner")
    assert (C.max_goals(env.settings), C.max_hours(env.settings)) == (2, 12)
