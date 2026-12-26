"""F125: the owner's settings of the sandbox: what each takes, what a change asks, the goals that may use it, and the
route of the Sandbox tab."""

from __future__ import annotations

import ast
import asyncio
import json
import re
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import CHAN, active, reset_goal_report_channel, set_goal  # noqa: F401
from sqlalchemy import event, update
from team_support import team_world, teams_on
from test_autonomy_routes import OWNER, _app, _send, agent_id, rig  # noqa: F401

from nous.autonomy import sandbox, sandbox_files
from nous.autonomy.registry import ENTRIES, SANDBOX, entry_by_key
from nous.autonomy.sandbox import GoalSandbox
from nous.autonomy.store import AutonomyStore
from nous.config import Settings
from nous.goals.store import GoalRefused, SandboxAsks, format_short_id
from nous.storage.models import AutonomySetting, AutonomySettingLog, Goal

ROOT = Path(__file__).resolve().parents[1]
MODE, HOME = "box_mode", "box_home_mode"
OPEN = "The web gate lets the home network through. No address is on the server's never list."
pg = pytest.mark.postgres_only


# ---- the entries (no database) -----------------------------------------------------------------------------------


def test_the_sandbox_entries_their_defaults_and_that_no_environment_variable_sets_one():
    rows = [(entry.key, entry.kind, entry.default) for entry in ENTRIES if entry.card == SANDBOX]
    assert rows == [(MODE, "switch", "off"), ("box_net_default", "switch", "open"), (HOME, "switch", "open")]
    settings = Settings(_env_file=None, agent_id="a")
    for key, _kind, default in rows:
        assert getattr(settings, key) == default and entry_by_key(key).check(default) is None
        assert key not in Settings.model_fields


@pytest.mark.parametrize(
    ("key", "good", "bad"),
    [
        (MODE, ["off", "on"], ["", "ON", None, True, ["on"], {}]),
        ("box_net_default", ["open", "allowlist", "off"], ["on", "closed", "", True, None]),
        (HOME, ["open", "closed"], ["on", "", None, False, ["open"]]),
    ],
)
def test_what_each_takes(key, good, bad):
    check = entry_by_key(key).check
    assert [check(value) for value in good] == [None] * len(good)
    for value in bad:
        assert check(value), value


def test_the_repositories_of_a_goal():
    for good in ([], ["owner/name"], ("Owner_1/Name.x", "a/_"), [f"a/b{n}" for n in range(200)]):
        assert sandbox.repositories_problem(good) is None
    for bad in (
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
    ):
        assert sandbox.repositories_problem(bad), bad


def test_only_turning_it_on_and_adding_a_repository_ask():
    mode, home = (entry_by_key(key).loosens for key in (MODE, HOME))
    assert "any command" in mode("off", "on") and mode("on", "off") is None and mode("on", "on") is None
    assert home("closed", "open") is None and home("open", "closed") is None
    asks = sandbox.goal_loosens
    none, on = GoalSandbox(), GoalSandbox(True)
    assert asks(none, on) == sandbox.ON_SENTENCE and asks(on, none) is None and asks(on, on) is None
    assert asks(GoalSandbox(True, False), on) is None and asks(on, GoalSandbox(True, False)) is None
    added = asks(GoalSandbox(True, True, ("a/b",)), GoalSandbox(True, True, ("a/b", "c/d")))
    assert "c/d" in added and "a/b" not in added and "nous-box/" in added and "deployed" in added
    assert asks(GoalSandbox(True, True, ("a/b", "c/d")), GoalSandbox(True, True, ("a/b",))) is None
    # While it is off nothing asks: what was listed then is named when it is turned on.
    assert asks(none, GoalSandbox(False, True, ("a/b",))) is None
    assert asks(on, GoalSandbox(False, True, ("a/b",))) is None
    both = asks(GoalSandbox(False, True, ("a/b",)), GoalSandbox(True, True, ("a/b",)))
    assert both.startswith(sandbox.ON_SENTENCE) and "a/b" in both


def test_merging_is_asked_once_for_each_repository_and_also_when_it_is_turned_on():
    asks = sandbox.goal_loosens
    listed = GoalSandbox(True, True, ("a/b", "c/d"))
    one = asks(listed, GoalSandbox(True, True, ("a/b", "c/d"), ("c/d",)))
    assert "pull request in c/d" in one and "a/b" not in one and "at once" in one
    assert asks(GoalSandbox(True, True, ("a/b",), ("a/b",)), GoalSandbox(True, True, ("a/b",))) is None
    assert asks(GoalSandbox(True, True, ("a/b",), ("a/b",)), GoalSandbox(True, True, ("a/b",), ("a/b",))) is None
    back = asks(GoalSandbox(False, True, ("a/b",), ("a/b",)), GoalSandbox(True, True, ("a/b",), ("a/b",)))
    assert back.startswith(sandbox.ON_SENTENCE) and "pull request in a/b" in back


def test_merging_only_in_a_listed_repository_spelled_the_same():
    problem = sandbox.goal_problem
    assert problem(GoalSandbox(True, True, ("o/Site",), ("o/Site",)), team=True, mixes=False) is None
    for merge in (("o/site",), ("o/other",), ("o/Site", "o/Site"), ("bad",)):
        assert problem(GoalSandbox(True, True, ("o/Site",), merge), team=True, mixes=False), merge


def test_what_the_journal_says():
    words = sandbox.goal_words
    assert words(GoalSandbox(), GoalSandbox(True, False, ("a/b",))) == (
        "Sandbox: its team may use it, home network closed, repository a/b added."
    )
    assert words(GoalSandbox(True, False, ("a/b",)), GoalSandbox()) == (
        "Sandbox: its team may not use it any more, home network open, repository a/b removed."
    )
    assert words(GoalSandbox(True, True, ("a/b",), ("a/b",)), GoalSandbox(True, True, ("a/b", "c/d"), ("c/d",))) == (
        "Sandbox: repository c/d added, merge allowed in c/d, merge no longer allowed in a/b."
    )


def test_whether_a_team_may_make_repositories_follows_the_team_tab_unless_its_goal_says():
    entry = entry_by_key(sandbox.MAKE_KEY)
    assert (entry.card, entry.kind, entry.default, entry.values) == ("team", "switch", "on", ("off", "on"))
    assert Settings(_env_file=None, agent_id="a").team_repositories_mode == "on"
    assert entry.loosens("off", "on") and entry.loosens("on", "off") is None and entry.check("yes")
    for standing, own, may in (("on", None, True), ("off", None, False), ("off", True, True), ("on", False, False)):
        goal = SimpleNamespace(sandbox_make=own)
        assert sandbox.may_make(SimpleNamespace(team_repositories_mode=standing), goal) is may
    # The goal's own value, and what it made, are read from its row; what it made is no part of a change.
    row = SimpleNamespace(
        sandbox=True, sandbox_home=False, sandbox_repositories=["o/a"], sandbox_merge=["o/a"], sandbox_make=False,
        sandbox_made=["o/a"],
    )  # fmt: skip
    own = GoalSandbox.of(row)
    assert (own.make, own.made) == (False, ("o/a",)) and own == GoalSandbox(True, False, ("o/a",), ("o/a",), False)
    assert own.columns()["sandbox_make"] is False and "sandbox_made" not in own.columns()


def test_a_made_repository_is_named_by_the_team_in_one_form():
    for good in ("site", "a", "my-site-2", "0", "a" * 40):
        assert sandbox.made_name_problem(good) is None, good
    for bad in ("", "A", "Site", "../x", "a/b", "-a", "a_b", "a.b", "a" * 41, "a b", None, 5):
        assert sandbox.made_name_problem(bad), bad
    assert sandbox.MADE_MAX == 3


def test_letting_its_team_make_repositories_asks_once():
    asks, words = sandbox.goal_loosens, sandbox.goal_words
    on = GoalSandbox(True)
    said = asks(on, GoalSandbox(True, make=True))
    assert "3 private repositories" in said and "deleted or renamed" in said
    assert asks(GoalSandbox(True, make=True), GoalSandbox(True, make=True)) is None
    assert asks(on, GoalSandbox(True, make=False)) is None and asks(on, GoalSandbox(True, make=None)) is None
    assert asks(GoalSandbox(), GoalSandbox(False, make=True)) is None  # nothing asks while it is off
    assert "3 private repositories" in asks(GoalSandbox(False, make=True), GoalSandbox(True, make=True))
    # Following a Team tab that says yes asks too: moving to it, and turning the sandbox on with it.
    assert sandbox.MAKE_SENTENCE in asks(GoalSandbox(True, make=False), on, tab=True)
    assert asks(GoalSandbox(True, make=False), on) is None  # the Team tab says no
    turned_on = asks(GoalSandbox(), on, tab=True)
    assert turned_on.startswith(sandbox.ON_SENTENCE) and sandbox.MAKE_SENTENCE in turned_on
    assert asks(GoalSandbox(), on) == sandbox.ON_SENTENCE
    assert asks(GoalSandbox(True, make=True), on, tab=True) is None and asks(on, on, tab=True) is None
    assert sandbox.MAKE_SENTENCE in asks(on, GoalSandbox(True, make=True), tab=True)  # yes holds when the tab says no
    assert words(on, GoalSandbox(True, make=True)) == "Sandbox: its team may make repositories."
    assert words(on, GoalSandbox(True, make=False)) == "Sandbox: its team may not make repositories."
    assert words(GoalSandbox(True, make=False), on) == "Sandbox: its team makes repositories as the Team tab says."


def test_a_goal_has_one_name_for_the_owner_and_one_for_the_sandbox():
    assert sandbox.folder_name("G-0012") == "g12" and sandbox.folder_ref("g12") == "G-0012"
    assert sandbox.folder_name("") == "" == sandbox.folder_name("g12")
    assert [sandbox.goal_ref(n) for n in (1, 12345)] == [format_short_id(n) for n in (1, 12345)]
    for name in (None, 12, "", "G12", "g012", "g", "g12\n", "other", "g10000"):
        assert sandbox.folder_ref(name) is None, name
    # The pattern of the programs, and the highest number they take.
    server = (ROOT / "box" / "server.py").read_text(encoding="utf-8")
    assert f'_GOAL = re.compile(r"{sandbox._FOLDER.pattern.replace("(", "").replace(")", "")}")' in server
    assert re.fullmatch(sandbox._FOLDER, f"g{sandbox.MAX_GOAL}") and sandbox.MAX_GOAL == 9999


def test_why_a_goal_may_not_use_it():
    settings = SimpleNamespace(box_mode="on")
    row = {"short_id": 12, "sandbox": True, "state": "active", "team": True, "mix_private_web": False}
    refusal = lambda **over: sandbox.goal_refusal(settings, SimpleNamespace(**{**row, **over}))  # noqa: E731
    assert refusal() is None
    assert refusal(sandbox=False) == "the owner has not allowed this goal the sandbox"
    for state in ("draft", "paused", "done", "failed", "cancelled"):
        assert refusal(state=state) == f"the goal is {state}"
    assert refusal(team=False) == refusal(mix_private_web=True) == "this goal's team cannot use the sandbox"
    assert "G-9999" in refusal(short_id=10_000)
    settings.box_mode = "off"
    assert refusal() == sandbox.OFF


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
    for part in ("box1", "box2", "gate", "keeper", "relay"):
        (status / part).mkdir(parents=True)
    monkeypatch.setattr(sandbox_files, "CONF", conf)
    monkeypatch.setattr(sandbox_files, "STATUS", status)

    def write(name: str, value: object) -> None:
        (status / name).write_text(json.dumps(value), encoding="utf-8")

    write.conf, write.status = conf, status
    return write


def ready(folders, goal: str = "g1", **gate) -> None:
    """What the programs write while everything is well: box 1 runs two commands of ``goal``."""
    now, stamp = int(time.time()), datetime.now(UTC).isoformat()
    for n, held, commands in ((1, goal, 2), (2, "", 0)):
        box = {"v": 2, "open": True, "why": [], "goal": held, "commands": commands, "idle": 0, "written": now}
        folders(f"box{n}/box.json", box)
    told = {"v": 1, "written": stamp, "started": stamp, "checked": stamp, "ok": True, "opened": True, "never": 0}
    folders("gate/gate.json", {**told, "home": "open", "home_since": stamp, "why": None, "settings": "ok", **gate})
    folders("relay/relay.json", {**told, "why": None, "list": "ok"})
    row = {"last": now, "snapshots": 1, "bytes": 0, "unreadable": 0, "problem": None}
    keeper = {"v": 2, "time": now, "ready": True, "doing": "idle", "problem": None, "goals": {goal: row}, "answers": []}
    folders("keeper/status.json", keeper)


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


async def _allow(w, goal, body=None, **over):
    """The owner's change of a goal's sandbox."""
    given = {"on": True, "home_open": True, "repositories": [], "confirm": True, **(body or {}), **over}
    own = GoalSandbox(given["on"], given["home_open"], tuple(given["repositories"]), tuple(given.get("merge", ())))
    was = given.get("was") or GoalSandbox.of(await w.store.get(goal.id))
    return await w.store.change_sandbox(goal.id, own, was=was, actor="owner", confirm=given["confirm"])


@pg
async def test_only_a_goal_with_a_team_that_does_not_mix_can_have_it(teams, folders):
    w = teams
    plain, good = await active(w), await active(w, team=True, title="Good")
    mixed = await active(w, team=True, title="Mixed")
    await set_goal(w, mixed, mix_private_web=True)
    for goal, words in ((plain, sandbox.NO_TEAM), (mixed, sandbox.MIXED)):
        with pytest.raises(GoalRefused, match=re.escape(words)):
            await _allow(w, goal)
        assert (await _allow(w, goal, on=False)).sandbox is False  # nothing is asked of one that has it off
    with pytest.raises(GoalRefused, match="owner/name"):
        await _allow(w, good, repositories=["name"])
    changed = await _allow(w, good, repositories=["a/b"], home_open=False)
    assert (changed.sandbox, changed.sandbox_home, changed.sandbox_repositories) == (True, False, ["a/b"])
    rows = await w.store.journal(good.id)
    assert rows[0].text == "Sandbox: its team may use it, home network closed, repository a/b added."
    assert (rows[0].kind, rows[0].actor) == ("state", "owner")


@pg
async def test_a_change_asks_changes_nothing_until_it_is_confirmed_and_is_written_once(teams, folders):
    w = teams
    goal = await active(w, team=True, title="Good")
    before = len(await w.store.journal(goal.id, limit=50))
    with pytest.raises(SandboxAsks, match="any command"):
        await _allow(w, goal, confirm=False)
    assert (await w.store.get(goal.id)).sandbox is False
    await _allow(w, goal)
    await _allow(w, goal, confirm=False)  # what it has already
    assert len(await w.store.journal(goal.id, limit=50)) == before + 1
    with pytest.raises(SandboxAsks, match="c/d"):
        await _allow(w, goal, repositories=["c/d"], confirm=False)
    for over in ({"home_open": False}, {"home_open": True}, {"on": False}):
        assert await _allow(w, goal, confirm=False, **over)


@pg
async def test_who_may_change_it_and_when(teams, folders):
    w = teams
    goal, paused = await active(w, team=True, title="Good"), await active(w, team=True, title="Paused")
    for actor in ("chain", "agent", "harness"):
        with pytest.raises(GoalRefused, match="only the owner"):
            await w.store.change_sandbox(goal.id, GoalSandbox(True), was=GoalSandbox(), actor=actor, confirm=True)
    with pytest.raises(GoalRefused, match="only the owner"):
        await w.store.create(
            title="T", objective="o", done_when="d", proposed_by="agent", origin_channel=CHAN, sandbox=GoalSandbox(True)
        )
    await set_goal(w, paused, state="paused", pause_reason="owner")
    assert (await _allow(w, paused)).sandbox is True and (await _allow(w, goal)).sandbox is True
    await set_goal(w, goal, state="done", finished_at=datetime.now(UTC))
    with pytest.raises(GoalRefused, match="is finished"):
        await _allow(w, goal, on=False)


@pg
async def test_a_new_goal_can_have_it_from_the_start(teams, folders):
    w = teams
    made = {"title": "T", "objective": "o", "done_when": "d", "proposed_by": "owner", "origin_channel": CHAN}
    goal = await w.store.create(**made, team=True, sandbox=GoalSandbox(True, False, ("a/b",)))
    assert (goal.sandbox, goal.sandbox_home, goal.sandbox_repositories) == (True, False, ["a/b"])
    texts = [row.text for row in await w.store.journal(goal.id)]
    assert "Sandbox: its team may use it, home network closed, repository a/b added." in texts
    plain = await w.store.create(**made, team=True)
    assert (plain.sandbox, plain.sandbox_home, plain.sandbox_repositories) == (False, True, [])
    assert not [row for row in await w.store.journal(plain.id) if "Sandbox" in row.text]
    with pytest.raises(GoalRefused, match="with a team"):
        await w.store.create(**made, sandbox=GoalSandbox(True))
    with pytest.raises(GoalRefused, match=re.escape(sandbox.MERGE_LATER)):
        await w.store.create(**made, team=True, sandbox=GoalSandbox(True, True, ("a/b",), ("a/b",)))


@pg
async def test_merging_is_saved_and_never_to_nous_own_repository(teams, folders):
    w = teams
    goal = await active(w, team=True, title="Good")
    own = w.env.settings.github_default_repo
    for name in (own, own.upper(), "tfatykhov/NOUS"):
        with pytest.raises(GoalRefused, match=re.escape(sandbox.OWN_REPOSITORY)):
            await _allow(w, goal, repositories=[name], merge=[name])
    with pytest.raises(SandboxAsks, match="pull request in o/site"):
        await _allow(w, goal, repositories=["o/site"], merge=["o/site"], confirm=False)
    changed = await _allow(w, goal, repositories=["o/site"], merge=["o/site"])
    assert (changed.sandbox_repositories, changed.sandbox_merge) == (["o/site"], ["o/site"])
    assert (await w.store.journal(goal.id))[0].text == (
        "Sandbox: its team may use it, repository o/site added, merge allowed in o/site."
    )
    gone = await _allow(w, goal, repositories=[], merge=[], confirm=False)
    assert (gone.sandbox_repositories, gone.sandbox_merge) == ([], [])


@pg
async def test_standing_network_is_public_only_and_owner_denial_survives_setting_changes(teams, folders):
    w = teams
    settings = w.env.settings
    settings._goal_resource_mode = "on"
    settings._box_mode = "on"
    solo = await active(w)
    team = await active(w, team=True)
    for goal in (solo, team):
        await set_goal(w, goal, sandbox_home=True, sandbox_repositories=["owner/private"])
    public = GoalSandbox(True, False, ())
    off = GoalSandbox(False, False, ())
    async with w.db.session() as s:
        grants = await sandbox.allowed(s, w.agent, settings)
    for goal in (solo, team):
        assert grants[f"g{goal.short_id}"] == public
        assert sandbox.goal_refusal(settings, await w.store.get(goal.id)) is None

    await w.store.change_sandbox(solo.id, off, was=public, actor="owner")
    settings._goal_resource_mode = "off"
    settings._goal_resource_mode = "on"
    assert not sandbox.effective(settings, await w.store.get(solo.id)).on
    async with w.db.session() as s:
        assert f"g{solo.short_id}" not in await sandbox.allowed(s, w.agent, settings)
    with pytest.raises(GoalRefused, match="public network"):
        await w.store.change_sandbox(solo.id, GoalSandbox(True, True, ()), was=off, actor="owner", confirm=True)
    with pytest.raises(GoalRefused, match="public network"):
        await w.store.change_sandbox(
            solo.id, GoalSandbox(True, False, ("o/a",), ("o/a",)), was=off, actor="owner", confirm=True
        )
    await w.store.change_sandbox(solo.id, public, was=off, actor="owner", confirm=True)
    assert sandbox.effective(settings, await w.store.get(solo.id)) == public
    await w.store.change_sandbox(
        team.id, GoalSandbox(True, True, ("owner/explicit",)), was=public, actor="owner", confirm=True
    )
    settings._goal_resource_mode = "off"
    assert sandbox.effective(settings, await w.store.get(team.id)) == GoalSandbox(True, True, ("owner/explicit",))
    assert sandbox.goal_refusal(settings, await w.store.get(solo.id)) is not None
    settings._box_mode = "off"
    assert sandbox.goal_refusal(settings, await w.store.get(team.id)) == sandbox.OFF


@pg
async def test_make_on_a_solo_standing_goal_is_kept_and_its_sandbox_stays_off(teams, folders):
    w = teams
    w.env.settings._goal_resource_mode = "on"
    w.env.settings._box_mode = "on"
    solo = await active(w)
    public = GoalSandbox(True, False, ())
    made = GoalSandbox(True, False, (), make=True)
    await w.store.change_sandbox(solo.id, replace(public, make=False), was=public, actor="owner")  # no grant: not asked
    await w.store.change_sandbox(solo.id, made, was=replace(public, make=False), actor="owner", confirm=True)
    row = await w.store.get(solo.id)
    assert (row.sandbox, row.sandbox_make, sandbox.effective(w.env.settings, row)) == (
        False, True, GoalSandbox(True, False, (), make=True),
    )  # fmt: skip


@pg
async def test_the_goals_that_may_use_it_are_those_no_rule_refuses(teams, folders):
    """``sandbox.allowed`` (a query) and ``sandbox.goal_refusal`` (a row) say the same."""
    w = teams
    made = [await active(w, team=True, title=str(n)) for n in range(5)]
    high = await active(w, team=True, title="High")
    await _allow(w, high)
    number = sandbox.MAX_GOAL + 1 + uuid.uuid4().int % 10**9
    await set_goal(w, high, short_id=number)  # the programs do not know this one
    for goal in made[:4]:
        await _allow(w, goal, repositories=["a/b"] if goal is made[0] else [])
    await set_goal(w, made[1], state="paused", pause_reason="owner")
    await set_goal(w, made[2], state="done", finished_at=datetime.now(UTC))
    w.env.settings._box_mode = "on"
    async with w.env.db.session() as session:
        may = await sandbox.allowed(session, w.agent)
        listed = [goal.title for goal in await sandbox.goal_rows(session, w.agent)]
        assert await sandbox.allowed(session, f"other-{uuid.uuid4().hex}") == {}
        assert await sandbox.goal_rows(session, f"other-{uuid.uuid4().hex}") == []
    rows = [await w.store.get(goal.id) for goal in (*made, high)]
    assert rows[-1].short_id == number
    free = {
        f"g{row.short_id}": GoalSandbox.of(row) for row in rows if sandbox.goal_refusal(w.env.settings, row) is None
    }
    assert may == free and set(free) == {f"g{made[0].short_id}", f"g{made[3].short_id}"}
    assert free[f"g{made[0].short_id}"].repositories == ("a/b",)
    assert listed == ["High", "3", "1", "0"]
    assert await w.settings_store._sandbox_goals() == may
    object.__setattr__(w.env.settings, "goals_enabled", False)
    assert await w.settings_store._sandbox_goals() == {}


@pg
async def test_a_change_is_made_to_what_the_owner_saw(teams, folders):
    w = teams
    goal = await active(w, team=True, title="Good")
    await _allow(w, goal)
    saw = GoalSandbox(True)
    await _allow(w, goal, on=False)
    for new in ({"repositories": ["a/b"]}, {"home_open": False}, {"on": False}):
        with pytest.raises(GoalRefused, match="changed since the page was read"):
            await _allow(w, goal, was=saw, **new)
    assert GoalSandbox.of(await w.store.get(goal.id)) == GoalSandbox()
    await _allow(w, goal, home_open=False)
    with pytest.raises(GoalRefused, match="changed since the page was read"):
        await _allow(w, goal, was=saw, repositories=["a/b"])
    assert GoalSandbox.of(await w.store.get(goal.id)) == GoalSandbox(True, False)


@pg
async def test_the_goals_the_harness_pauses_reach_the_files_once_that_is_committed(teams, folders, monkeypatch):
    from goals_support import goal_tools, started

    from nous.storage.models import GoalSession

    w = teams
    object.__setattr__(w.env.settings, "goals_max_active_sessions", 5)
    told = []
    monkeypatch.setattr(sandbox_files, "goals_changed", lambda: told.append(1))

    def new() -> int:
        count = len(told)
        told.clear()
        return count

    one, two, three = [await active(w, team=True, title=str(n)) for n in range(3)]
    _root, row = await started(w, two)
    _root, third = await started(w, three)
    new()
    async with w.env.db.session() as s:
        assert await w.driver._paused(s, one.id, "budget", "Paused: budget.")
        await s.rollback()
    assert new() == 0
    async with w.env.db.session() as s:
        event.listen(s.sync_session, "after_commit", lambda _session: told.append("committed"))
        assert await w.driver._paused(s, one.id, "budget", "Paused: budget.")
        assert new() == 0
        await s.commit()
    assert told == ["committed", 1]  # not before: what is read then is the change
    new()
    note, _plan = goal_tools(w, two, row)
    w.env.settings._goal_review_enabled = False  # a claim that pauses the goal at once, as with the review off
    _said, is_error = await note(kind="done_claim", text="Every map is drawn.")
    assert not is_error and (await w.store.get(two.id)).state == "paused" and new() >= 1
    async with w.env.db.session() as s:
        goal = await s.get(Goal, three.id, with_for_update=True)
        session = await s.get(GoalSession, third.id)
        values = {"outcome": "interrupted", "spent": 0, "steps": 0, "summary": None, "cancelled_by_owner": True}
        assert await w.driver._end(s, goal, session, datetime.now(UTC), **values)
        assert new() == 0
        await s.commit()
    assert (await w.store.get(three.id)).state == "paused" and new() >= 1


@pg
async def test_the_settings_of_an_earlier_version_are_in_no_list_of_limits(teams, folders):
    w = teams
    async with w.env.db.session() as s:
        for key, new in (("box_goal", "G-0012"), ("box_repositories", ["a/b"]), ("max_turns", 20)):
            row = {"agent_id": w.agent, "key": key, "old_value": None, "new_value": new, "actor": "owner"}
            s.add(AutonomySettingLog(**row))
        await s.commit()
    listed = (await _get(w, "/autonomy/log?kind=limits"))["changes"]
    assert [row["key"] for row in listed] == ["max_turns"]


@pg
async def test_a_goal_that_changes_reaches_the_files_at_once(teams, folders):
    w = teams
    goal = await active(w, team=True, title="Good")
    ready(folders)
    w.env.settings._box_mode = "on"
    w.settings_store.sandbox.start()

    async def told(there: bool) -> None:
        for _ in range(400):
            try:
                if (f"g{goal.short_id}" in json.loads((folders.conf / "gate.json").read_text())["goals"]) is there:
                    return
            except (OSError, ValueError):
                pass
            await asyncio.sleep(0.01)
        raise AssertionError("not in time")

    await told(False)
    await _allow(w, goal)
    await told(True)
    await w.store.pause(goal.id, actor="owner")
    await told(False)


def _ref(goal: Goal) -> str:
    return sandbox.goal_ref(goal.short_id)


@pg
@pytest.mark.parametrize(("key", "value"), [(MODE, "on")])
async def test_it_is_saved_after_the_confirmation_and_read_at_once(rig, folders, key, value):  # noqa: F811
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
    assert body["goals"] == []
    await _allow(w, goal, repositories=["a/b"])
    ready(folders, f"g{goal.short_id}")
    await w.settings_store.set_entry(MODE, "on", "owner", confirm=True)
    body = await _get(w, "/autonomy/sandbox")
    text = f"On. 1 active goal may use it. All checks pass. {OPEN} 2 commands running."
    assert body["status"] == {"tone": "ok", "text": text, "since": None}
    [row] = body["goals"]
    assert row.pop("last_snapshot") and row == {
        "ref": _ref(goal),
        "title": "Good",
        "state": "active",
        "home_open": True,
        "repositories": 1,
        "running": True,
        "no_snapshot": None,
    }
    await set_goal(w, goal, state="paused", pause_reason="owner")
    body = await _get(w, "/autonomy/sandbox")
    assert body["goals"][0]["state"] == "paused" and "No active goal may use it yet." in body["status"]["text"]
    object.__setattr__(w.env.settings, "goals_enabled", False)
    assert (await _get(w, "/autonomy/sandbox"))["goals"] == []
    object.__setattr__(w.env.settings, "goals_enabled", True)
    await set_goal(w, goal, state="cancelled", pause_reason=None, finished_at=datetime.now(UTC))
    assert (await _get(w, "/autonomy/sandbox"))["goals"] == []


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

    await _allow(teams, await active(teams, team=True))
    ready(folders)
    body = await _get(teams, "/autonomy/sandbox")
    assert set(body) | {"message"} == fields("SandboxAnswer")
    for entry in body["entries"]:
        assert set(entry) | {"models_page"} == fields("EntryRow", shared)  # sent only for a row the Models page owns
    assert set(body["goals"][0]) == fields("SandboxGoal")
    assert set(body["status"]) == fields("SandboxStatus")
    assert words("Tone") == {"off", "ok", "warn", "error"}
    assert [entry["key"] for entry in body["entries"]] == [MODE, "box_net_default", HOME]


@pg
async def test_a_session_of_the_goal_asks_for_a_snapshot_before_its_work(teams, folders, monkeypatch):
    from nous.goals.driver import GoalDriver

    w = teams
    (folders.conf / "keeper").mkdir()
    goal, other = await active(w, team=True, title="First"), await active(w, team=True, title="Other")
    object.__setattr__(w.env.settings, "goals_max_active_sessions", 5)
    w.env.settings._box_mode = "on"
    await _allow(w, goal)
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


def test_the_reference_names_every_refusal_code_of_the_relay():
    root = Path(__file__).parents[1]
    told = ast.get_docstring(ast.parse((root / "box/relay.py").read_text(encoding="utf-8"))) or ""
    listed = re.search(r"X-Relay`` header: (.*?) \(429", told, re.S)
    codes = [code.strip() for code in listed.group(1).split(",")] if listed else []
    doc = (root / "docs/reference/sandbox.md").read_text(encoding="utf-8")
    table = doc[doc.index("### Relay refusal codes") : doc.index("## Relay HTTP operations")]
    assert len(codes) > 30 and [code for code in codes if f"`{code}`" not in table] == []
