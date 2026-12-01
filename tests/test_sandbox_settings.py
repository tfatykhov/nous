"""F125: the owner's settings of the sandbox: what each takes, what a change asks, the goals it can be given to, and the
route of the Sandbox tab."""

from __future__ import annotations

import ast
import json
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import CHAN, active, reset_goal_report_channel, set_goal  # noqa: F401
from sqlalchemy import update
from team_support import team_world, teams_on
from test_autonomy_routes import OWNER, _app, _send, agent_id, rig  # noqa: F401

from nous.autonomy import sandbox, sandbox_files
from nous.autonomy.registry import ENTRIES, SANDBOX, entry_by_key
from nous.autonomy.store import AutonomyStore
from nous.config import Settings
from nous.goals.store import format_short_id
from nous.storage.models import AutonomySetting, Goal

ROOT = Path(__file__).resolve().parents[1]
MODE, GOAL, HOME, REPOS = "box_mode", "box_goal", "box_home_mode", "box_repositories"
OPEN = "The web gate lets the home network through. No address is on the server's never list."
pg = pytest.mark.postgres_only


# ---- the entries (no database) -----------------------------------------------------------------------------------


def test_the_four_entries_their_defaults_and_that_no_environment_variable_sets_one():
    rows = [(entry.key, entry.kind, entry.default) for entry in ENTRIES if entry.card == SANDBOX]
    assert rows == [(MODE, "switch", "off"), (GOAL, "goal", ""), (HOME, "switch", "open"), (REPOS, "list", ())]
    settings = Settings(_env_file=None, agent_id="a")
    for key, _kind, default in rows:
        assert getattr(settings, key) == default and entry_by_key(key).check(default) is None
        assert key not in Settings.model_fields


@pytest.mark.parametrize(
    ("key", "good", "bad"),
    [
        (MODE, ["off", "on"], ["", "ON", None, True, ["on"], {}]),
        (HOME, ["open", "closed"], ["on", "", None, False, ["open"]]),
        (
            GOAL,
            ["", "G-0001", "G-12345"],
            ["g-0001", "G-1", "G-00012", "G-0000", "G-0001\n", "G-١٢٣٤", 1, None, ["G-0001"], "G-" + "9" * 19],
        ),
        (
            REPOS,
            [[], ["owner/name"], ["Owner_1/Name.x", "a/_"], [f"a/b{n}" for n in range(200)]],
            [
                "owner/name",
                None,
                [1],
                [["a/b"]],
                ["owner"],
                ["a/b/c"],
                ["a/b.git"],
                ["a/."],
                ["a/.."],
                ["-a/b"],
                ["a b/c"],
                ["a/b\n"],
                ["a/b", "A/B"],
                ["https://code.example/a/b"],
                [f"{'a' * 65}/b"],
                [f"a/{'b' * 101}"],
                [f"a/b{n}" for n in range(201)],
            ],
        ),
    ],
)
def test_what_each_takes(key, good, bad):
    check = entry_by_key(key).check
    assert [check(value) for value in good] == [None] * len(good)
    for value in bad:
        assert check(value), value


def test_only_turning_it_on_and_adding_a_repository_ask():
    mode, goal, home, repos = (entry_by_key(key).loosens for key in (MODE, GOAL, HOME, REPOS))
    assert "any command" in mode("off", "on") and mode("on", "off") is None and mode("on", "on") is None
    assert goal("", "G-0012") is None and home("closed", "open") is None and home("open", "closed") is None
    added = repos(("a/b",), ["a/b", "c/d"])
    assert "c/d" in added and "a/b" not in added and "nous-box/" in added and "deployed" in added
    assert repos(("a/b", "c/d"), ["a/b"]) is None


def test_a_goal_has_one_name_for_the_owner_and_one_for_the_box():
    assert sandbox.folder_name("G-0012") == "g12" and sandbox.folder_ref("g12") == "G-0012"
    assert sandbox.folder_name("") == "" == sandbox.folder_name("g12")
    assert [sandbox.goal_ref(n) for n in (1, 12345)] == [format_short_id(n) for n in (1, 12345)]
    for name in (None, 12, "", "G12", "g012", "g", "g12\n", "other"):
        assert sandbox.folder_ref(name) is None, name
    # The pattern of the box's programs (box/server.py, box/keeper.py).
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", sandbox.folder_name("G-" + "9" * 18))


def test_the_folder_stays_with_its_goal():
    assert sandbox.fixed_problem("G-0012", "G-0013") == "The folder belongs to G-0012. Moving it comes later."
    assert sandbox.fixed_problem("G-0012", "G-0012") is sandbox.fixed_problem("G-0012", "") is None
    assert sandbox.fixed_problem(None, "G-0013") is None


def test_the_settings_run_no_command_and_import_nothing_of_the_box():
    for path in ("nous/autonomy/sandbox.py", "nous/autonomy/sandbox_files.py"):
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        names |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        assert not {name for name in names if {"subprocess", "socket", "box"} & set(name.split("."))}, path


# ---- with the store (real Postgres) ------------------------------------------------------------------------------


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """The two folders of the box, empty; ``folders(name, value)`` writes a status file."""
    conf, status = tmp_path / "conf", tmp_path / "status"
    conf.mkdir()
    for part in ("box", "gate", "keeper", "relay"):
        (status / part).mkdir(parents=True)
    monkeypatch.setattr(sandbox_files, "CONF", conf)
    monkeypatch.setattr(sandbox_files, "STATUS", status)

    def write(name: str, value: object) -> None:
        (status / name).write_text(json.dumps(value), encoding="utf-8")

    write.conf, write.status = conf, status
    return write


def ready(folders, goal: str = "g1", **gate) -> None:
    """What the four programs write while everything is well."""
    now, stamp = int(time.time()), datetime.now(UTC).isoformat()
    folders("box/box.json", {"v": 1, "open": True, "why": [], "goal": goal, "commands": 2, "written": now})
    told = {"v": 1, "written": stamp, "started": stamp, "checked": stamp, "ok": True, "opened": True, "never": 0}
    folders("gate/gate.json", {**told, "home": "open", "home_since": stamp, "why": None, "settings": "ok", **gate})
    folders("relay/relay.json", {**told, "why": None, "list": "ok"})
    folders("keeper/goal.json", {"v": 1, "goal": goal, "state": "ready", "time": now})
    folders("keeper/status.json", {"v": 1, "time": now, "goal": goal, "problem": None, "answers": [], "activity": "ok"})


def started(folders) -> list[dict]:
    return [json.loads(path.read_text()) for path in sorted((folders.conf / "keeper").glob("start-*.json"))]


async def _get(r, path):
    answer = await _send(r.app, "GET", path, headers=OWNER)
    assert answer.status_code == 200, answer.text
    return answer.json()


@pytest.fixture
async def teams(runner_env, db):  # noqa: F811
    """A goal world with teams on and the settings store of its agent: ``(world, store)``."""
    w = await team_world(runner_env)
    object.__setattr__(w.env.settings, "autonomy_settings_enabled", True)
    store = AutonomyStore(w.env.db, w.env.settings)
    await store.load()
    teams_on(w.env.settings)  # the load set every entry to what is saved
    w.settings_store = store
    w.app = _app(w.env.db, w.env.settings, store)
    yield w
    await store.close()


async def _refused(w, ref: str) -> str:
    answer = await _send(w.app, "PUT", f"/autonomy/entries/{GOAL}", headers=OWNER, json={"value": ref, "confirm": True})
    assert answer.status_code == 409, answer.text
    return answer.json()["error"]


@pg
async def test_only_a_goal_that_can_work_with_a_team_can_have_it(teams, folders):
    w = teams
    plain, good = await active(w), await active(w, team=True, title="Good")
    mixed, paused = await active(w, team=True, title="Mixed"), await active(w, team=True, title="Paused")
    waiting = await w.store.create(
        title="Draft", objective="o", done_when="d", proposed_by="owner", origin_channel=CHAN, team=True
    )
    await set_goal(w, mixed, mix_private_web=True)
    await set_goal(w, paused, state="paused", pause_reason="owner")
    refs = {goal.title: sandbox.goal_ref(goal.short_id) for goal in (plain, good, mixed, paused, waiting)}
    assert "has no team" in await _refused(w, refs[plain.title])
    assert "cannot have the sandbox" in await _refused(w, refs["Mixed"])
    assert "is paused" in await _refused(w, refs["Paused"])
    assert "There is no goal" in await _refused(w, "G-999999999")
    body = await _get(w, "/autonomy/sandbox")
    assert {(row["ref"], row["title"]) for row in body["goals"]} == {(refs["Good"], "Good"), (refs["Draft"], "Draft")}
    for ref in (refs["Good"], refs["Draft"]):
        done = await _send(w.app, "PUT", f"/autonomy/entries/{GOAL}", headers=OWNER, json={"value": ref})
        assert done.status_code == 200 and w.env.settings.box_goal == ref
    await set_goal(w, good, state="done", finished_at=datetime.now(UTC))
    assert "is finished" in await _refused(w, refs["Good"])


@pg
async def test_another_goal_than_the_folders_is_refused_and_none_is_not(teams, folders):
    w = teams
    first, other = await active(w, team=True, title="First"), await active(w, team=True, title="Other")
    ready(folders, f"g{first.short_id}")
    told = await _refused(w, sandbox.goal_ref(other.short_id))
    assert told == f"The folder belongs to {sandbox.goal_ref(first.short_id)}. Moving it comes later."
    assert w.env.settings.box_goal == ""
    assert await w.settings_store.set_entry(GOAL, sandbox.goal_ref(first.short_id), "owner", confirm=True)
    assert await w.settings_store.set_entry(GOAL, "", "owner")
    # Also while the keeper names none, once it gave the folder to the first.
    await w.settings_store.sandbox.sync()
    folders("keeper/goal.json", {"v": 1, "goal": None, "state": "none", "time": 1})
    assert await _refused(w, sandbox.goal_ref(other.short_id)) == told


@pg
async def test_a_goal_of_another_agent_is_not_there(teams, folders):
    goal = await active(teams, team=True)
    async with teams.env.db.session() as session:
        found = await sandbox.goal_stored_problem(session, f"other-{uuid.uuid4().hex}", "", "G-9")
        told = await sandbox.goal_stored_problem(session, f"other-{uuid.uuid4().hex}", "", ref := _ref(goal))
        assert found is None and told == f"There is no goal {ref}."
        assert await sandbox.goal_rows(session, f"other-{uuid.uuid4().hex}") == []
        assert await sandbox.goal_state(session, f"other-{uuid.uuid4().hex}", ref) is None
        assert await sandbox.goal_state(session, teams.agent, ref) == "active"


def _ref(goal: Goal) -> str:
    return sandbox.goal_ref(goal.short_id)


@pg
@pytest.mark.parametrize(("key", "value"), [(MODE, "on"), (REPOS, ["owner/Name"])])
async def test_each_is_saved_after_the_confirmation_and_read_at_once(rig, folders, key, value):  # noqa: F811
    r = await rig()
    path = f"/autonomy/entries/{key}"
    asked = await _send(r.app, "PUT", path, headers=OWNER, json={"value": value})
    assert asked.status_code == 409 and asked.json()["needs_confirm"] is True
    assert getattr(r.settings, key) == entry_by_key(key).default
    done = await _send(r.app, "PUT", path, headers=OWNER, json={"value": value, "confirm": True})
    assert done.status_code == 200 and done.json()["entry"]["value"] == value
    assert getattr(r.settings, key) == (tuple(value) if isinstance(value, list) else value)
    again = AutonomyStore(r.store._db, Settings(_env_file=None, agent_id=r.settings.agent_id))
    again._settings.autonomy_settings_enabled = True
    await again.load()
    assert getattr(again._settings, key) == getattr(r.settings, key)


@pg
async def test_the_home_network_closes_and_opens_at_once(rig, folders):  # noqa: F811
    r = await rig()
    for word in ("closed", "open"):
        done = await _send(r.app, "PUT", f"/autonomy/entries/{HOME}", headers=OWNER, json={"value": word})
        assert done.status_code == 200 and r.settings.box_home_mode == word


@pg
async def test_a_saved_home_word_that_is_not_known_is_closed(rig, db, folders):  # noqa: F811
    r = await rig()
    await r.store.set_entry(HOME, "closed", "owner")
    async with db.session() as session:
        await session.execute(
            update(AutonomySetting).where(AutonomySetting.agent_id == r.settings.agent_id).values(value="devices")
        )
        await session.commit()
    again = AutonomyStore(r.store._db, Settings(_env_file=None, agent_id=r.settings.agent_id))
    again._settings.autonomy_settings_enabled = True
    await again.load()
    assert again.loaded and again._settings.box_home_mode == "closed" == again.shown_value(HOME)
    assert await again.set_entry(HOME, "open", "owner") and again._settings.box_home_mode == "open"


@pg
async def test_a_change_of_one_wakes_the_writer_and_of_another_setting_does_not(rig, folders):  # noqa: F811
    r = await rig()
    for send, woken in (
        (lambda: r.store.set_entry(HOME, "closed", "owner"), True),
        (lambda: r.store.clear_entry(HOME, "owner"), True),
        (lambda: r.store.set_entry("request_checks_mode", "on", "owner"), False),
    ):
        r.store.sandbox._changed.clear()
        await send()
        assert r.store.sandbox._changed.is_set() is woken


@pg
async def test_what_the_tab_is_told(teams, folders):
    w = teams
    goal = await active(w, team=True, title="Good")
    body = await _get(w, "/autonomy/sandbox")
    assert body["status"] == {"tone": "off", "text": sandbox_files.NOT_INSTALLED, "since": None}
    assert [row["title"] for row in body["goals"]] == ["Good"]
    object.__setattr__(w.env.settings, "goals_enabled", False)
    assert (await _get(w, "/autonomy/sandbox"))["goals"] == []
    object.__setattr__(w.env.settings, "goals_enabled", True)
    ready(folders, f"g{goal.short_id}")
    await w.settings_store.set_entry(MODE, "on", "owner", confirm=True)
    await w.settings_store.set_entry(GOAL, _ref(goal), "owner", confirm=True)
    body = await _get(w, "/autonomy/sandbox")
    assert body["status"] == {
        "tone": "ok",
        "text": f"On for {_ref(goal)}. All checks pass. {OPEN} 2 commands running.",
        "since": None,
    }
    await set_goal(w, goal, state="cancelled", finished_at=datetime.now(UTC))
    assert "is finished" in (await _get(w, "/autonomy/sandbox"))["status"]["text"]


@pg
async def test_while_the_saved_settings_could_not_be_read_nothing_is_listed(rig, folders):  # noqa: F811
    r = await rig()
    r.store.loaded = False
    body = await _get(r, "/autonomy/sandbox")
    assert body["loaded"] is False and body["message"] and "entries" not in body


@pg
async def test_each_shape_has_exactly_the_fields_the_screen_reads(teams, folders):
    source = (ROOT / "dashboard-app/src/lib/sandbox_settings.ts").read_text(encoding="utf-8")
    shared = (ROOT / "dashboard-app/src/lib/autonomy_settings.ts").read_text(encoding="utf-8")

    def fields(name: str, text: str = source) -> set[str]:
        body = re.search(rf"export interface {name} \{{(.*?)\n?\}}", text, re.S).group(1)
        body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
        return set(re.findall(r"(?:^|[;\n]|\s)\s*(\w+)\??:", body))

    def words(name: str) -> set[str]:
        return set(re.findall(r"'(\w+)'", re.search(rf"export type {name} =([^;]*);", source).group(1)))

    await active(teams, team=True)
    ready(folders)
    body = await _get(teams, "/autonomy/sandbox")
    assert set(body) | {"message"} == fields("SandboxAnswer")
    for entry in body["entries"]:
        assert set(entry) == fields("EntryRow", shared)
    assert set(body["goals"][0]) == fields("GoalChoice")
    assert set(body["status"]) == fields("SandboxStatus")
    assert words("Tone") == {"off", "ok", "warn", "error"}
    assert [entry["key"] for entry in body["entries"]] == [MODE, GOAL, HOME, REPOS]


@pg
async def test_a_session_of_the_goal_asks_for_a_snapshot_before_its_work(teams, folders, monkeypatch):
    from nous.goals.driver import GoalDriver

    w = teams
    (folders.conf / "keeper").mkdir()
    goal, other = await active(w, team=True, title="First"), await active(w, team=True, title="Other")
    object.__setattr__(w.env.settings, "goals_max_active_sessions", 5)
    w.env.settings._box_mode, w.env.settings._box_goal = "on", _ref(goal)
    at_publish = []
    real = GoalDriver._publish

    async def publish(self, *args):
        at_publish.append(len(started(folders)))
        return await real(self, *args)

    monkeypatch.setattr(GoalDriver, "_publish", publish)
    assert await w.driver.start_session(other.id, trigger="run_now") is not None
    assert await w.driver.start_session(goal.id, trigger="run_now") is not None
    assert at_publish == [0, 1]
    [request] = started(folders)
    assert (request["op"], request["id"]) == ("session_start", f"start-1-g{goal.short_id}")
