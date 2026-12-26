"""The owner's settings of goals with a team: their values, what a change of one asks, that each is read when it is
used, and what the Team tab is told of the checks of today."""

from __future__ import annotations

import ast
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import active, reset_goal_report_channel  # noqa: F401
from team_support import team_session, team_task, team_world
from test_autonomy_routes import OWNER, _send, agent_id, rig  # noqa: F401
from test_worker_options_store import _get, skill  # noqa: F401

from nous import worker_options
from nous.autonomy import team as team_tab
from nous.autonomy.registry import LIMITS, TEAM, entry_by_key
from nous.config import Settings
from nous.goals import team
from nous.storage.models import TeamCheck

ROOT = Path(__file__).resolve().parents[1]
NUMBERS = {
    "team_size_default": (1, 6, 5, "team_size"),
    "team_tasks_default": (1, 24, 12, "tasks_per_session"),
    "team_rounds_default": (2, 40, 12, "planning_rounds"),
    "team_session_budget_default": (100_000, 5_000_000, 2_000_000, "session_budget"),
    "team_task_cap_default": (20_000, 500_000, 300_000, "task_token_cap"),
}


def test_both_switches_start_off_and_no_environment_variable_sets_one():
    settings = Settings(_env_file=None, agent_id="a")
    for key, start in (
        ("coordinator_mode", "off"),
        ("team_formation_mode", "off"),
        ("goal_resource_mode", "off"),
        ("brief_check_mode", "refuse"),
        ("team_task_extension_mode", "auto"),
        ("brief_check_model", "claude-haiku-5-5"),
        ("file_analysis_model", "claude-haiku-5-5"),
    ):
        entry = entry_by_key(key)
        assert entry.card == TEAM and entry.kind == "switch" and entry.default == start == getattr(settings, key)
        assert key not in Settings.model_fields
    assert team.off(settings) == team.OFF


@pytest.mark.parametrize(
    ("key", "good", "bad"),
    [
        ("coordinator_mode", ["off", "on"], ["", "yes", None, True, ["on"]]),
        ("team_formation_mode", ["off", "on"], ["", "yes", None, True, ["on"]]),
        ("goal_resource_mode", ["off", "on"], ["", "yes", None, True, ["on"]]),
        ("brief_check_mode", ["refuse", "check", "skip"], ["off", "on", None, 1, ["check"]]),
        (
            "brief_check_model",
            ["claude-haiku-5-5"],
            ["", "gpt-9", "Claude-x", "xclaude-", None, 5, ["claude-x"], "claude-" + "x" * 80],
        ),
        (
            "file_analysis_model",
            ["claude-haiku-5-5"],
            ["", "gpt-9", "Claude-x", "xclaude-", None, 5, ["claude-x"], "claude-" + "x" * 80],
        ),
    ],
)
def test_what_each_takes(key, good, bad):
    check = entry_by_key(key).check
    assert [check(value) for value in good] == [None] * len(good)
    assert all(check(value) for value in bad)


def test_what_asks_to_be_confirmed():
    mode, check, model = (
        entry_by_key(k).loosens for k in ("coordinator_mode", "brief_check_mode", "brief_check_model")
    )
    assert mode("off", "on") and mode("on", "on") is None and mode("on", "off") is None
    assert (
        check("check", "skip")
        == check("refuse", "skip")
        == ("What the coordinator writes in a brief may then go online unchecked.")
    )
    assert (
        check("refuse", "check") is check("skip", "check") is check("skip", "refuse") is check("skip", "skip") is None
    )
    assert model("claude-a", "claude-b") is None


def test_the_numbers_are_limits_in_the_databases_ranges():
    by_key = {limit.key: limit for limit in LIMITS}
    settings = Settings(_env_file=None, agent_id="a")
    for key, (low, high, start, column) in NUMBERS.items():
        assert (by_key[key].low, by_key[key].high, getattr(settings, key)) == (low, high, start)
        assert team.starting(settings)[column] == start
    sql = (ROOT / "sql/migrations/127_goal_teams.sql").read_text(encoding="utf-8")
    for _key, (low, high, _start, column) in NUMBERS.items():
        assert f"{column} BETWEEN {low} AND {high}" in " ".join(sql.split()), column
    assert (by_key["brief_checks_per_day"].low, by_key["brief_checks_per_day"].high) == (1, 1000)


@pytest.mark.postgres_only
async def test_a_goal_gets_the_numbers_as_they_are_when_it_is_made_and_keeps_them(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    for key, (low, _high, _start, _column) in NUMBERS.items():
        setattr(w.env.settings, key, low)
    goal = await active(w, team=True)
    for _key, (low, high, _start, column) in NUMBERS.items():
        assert getattr(goal, column) == low
    for key, (_low, high, _start, _column) in NUMBERS.items():
        setattr(w.env.settings, key, high)
    again = await w.store.get(goal.id)
    assert again.team_size == 1 and (await active(w, team=True, title="Another")).team_size == 6


@pytest.mark.postgres_only
async def test_each_is_saved_and_read_at_its_next_use(rig):  # noqa: F811
    r = await rig()
    for key, value, confirm in (
        ("coordinator_mode", "on", True),
        ("team_formation_mode", "on", True),
        ("goal_resource_mode", "on", True),
        ("brief_check_mode", "skip", True),
        ("team_task_extension_mode", "off", False),
        ("brief_check_model", "claude-opus-5-5", False),
        ("file_analysis_model", "claude-opus-5-5", False),
    ):
        if confirm:
            asked = await _send(r.app, "PUT", f"/autonomy/entries/{key}", headers=OWNER, json={"value": value})
            assert asked.status_code == 409 and asked.json()["needs_confirm"] is True
            assert getattr(r.settings, key) == entry_by_key(key).default
        done = await _send(
            r.app, "PUT", f"/autonomy/entries/{key}", headers=OWNER, json={"value": value, "confirm": confirm}
        )
        assert done.status_code == 200, done.text
        assert getattr(r.settings, key) == value
        back = await _send(r.app, "DELETE", f"/autonomy/entries/{key}", headers=OWNER)
        assert back.status_code == 200 and getattr(r.settings, key) == entry_by_key(key).default


@pytest.mark.postgres_only
@pytest.mark.parametrize("model_key", ["brief_check_model", "file_analysis_model"])
async def test_the_model_of_the_check_is_one_of_the_claude_models_offered(rig, model_key):  # noqa: F811
    r = await rig()
    r.settings._worker_models = ("other-model", "claude-own")
    body = await _get(r, "/autonomy/team")
    [row] = [e for e in body["entries"] if e["key"] == model_key]
    assert "claude-own" in row["values"] and "other-model" not in row["values"]
    assert all(value.startswith("claude-") for value in row["values"])
    for value in ("other-model", "claude-never-heard-of", "claude"):
        refused = await _send(r.app, "PUT", f"/autonomy/entries/{model_key}", headers=OWNER, json={"value": value})
        assert refused.status_code == 400, value
    for key in ("coordinator_mode", "brief_check_mode"):  # their values are fixed
        [row] = [e for e in body["entries"] if e["key"] == key]
        assert row["values"] == list(entry_by_key(key).values)


@pytest.mark.postgres_only
async def test_a_stored_value_that_cannot_stand_is_the_default(rig):  # noqa: F811
    r = await rig()
    for key in ("coordinator_mode", "brief_check_mode", "brief_check_model", "file_analysis_model"):
        entry = entry_by_key(key)
        r.store._apply_entry(entry, "something else", stored=True)
        assert getattr(r.settings, key) == entry.default


def test_none_is_read_when_the_app_is_built():
    """Each is read where it is used, so a change holds from the next use on."""
    names = {
        "coordinator_mode",
        "team_formation_mode",
        "goal_resource_mode",
        "brief_check_mode",
        "brief_check_model",
        "brief_checks_per_day",
        "file_analysis_model",
        "goal_auto_finish_mode",
        "goal_review_enabled",
        "goal_review_model",
        "team_online_shared_mode",
        "team_read_only_tools",
        "team_private_skills",
        "team_public_facts",
        "team_shareable_folders",
        "team_closed_folders",
        "team_repositories_mode",
        *NUMBERS,
    }
    for path in (ROOT / "nous").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in (
                "__init__",
                "create_components",
            ):
                for leaf in ast.walk(node):
                    assert not (isinstance(leaf, ast.Attribute) and leaf.attr in names), (path.name, node.name)


@pytest.mark.postgres_only
async def test_the_tab_is_told_the_checks_of_today(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    goal, _root, row = await team_session(w)
    base = {"agent_id": w.agent, "goal_id": goal.id, "session_id": row.id, "text_hash": "h", "round": 1}
    base |= {"model": "m", "version": "v"}
    old = datetime.now(UTC) - timedelta(days=2)
    async with w.db.session() as s:
        s.add_all(
            [
                TeamCheck(**base, result="clean", calls=1),
                TeamCheck(**base, result="clean", calls=2),
                TeamCheck(**base, result="found", calls=1),
                TeamCheck(**base, result="unavailable", calls=0),
                TeamCheck(**base, result="clean", calls=1, at=old),
                TeamCheck(**{**base, "agent_id": f"other-{uuid.uuid4().hex[:8]}"}, result="clean", calls=1),
                team_task(w, goal, row, None, 1, not_started="found"),
                team_task(w, goal, row, None, 2, not_started="found_twice", round_at=old),
                team_task(w, goal, row, uuid.uuid4(), 3),
            ]
        )
        await s.commit()
        assert await team_tab.check_counts(s, w.agent) == {
            "clean": 2,
            "found": 1,
            "unavailable": 1,
            "requests": 4,
            "not_started": 1,
        }
        assert sum((await team_tab.check_counts(s, "nobody")).values()) == 0


# ---- member types ------------------------------------------------------------------------------------------------

TYPE = {"about": "Finds prices on the web.", "tools": ["web_search", "web_fetch"]}


def test_member_types_are_a_team_setting_held_to_the_rule_of_one_list():
    entry = entry_by_key("worker_member_types")
    assert (entry.card, entry.kind, entry.default) == (TEAM, "types", {})
    assert dict(Settings(_env_file=None, agent_id="a").worker_member_types) == {}
    good = {"researcher": TYPE, "web-2": {**TYPE, "role": "Price reader", "model": "claude-x"}}
    assert entry.check({}) is None and entry.check(good) is None
    assert entry.loosens({}, good) is None
    for bad, words in [
        ({"r": {"about": "Reads and posts.", "tools": ["read_file", "web_search"]}}, "cannot both read private things"),
        ({"r": {**TYPE, "tools": ["no_such_tool"]}}, "there is no such tool"),
        ({"r": {**TYPE, "tools": ["db_query"]}}, "cannot be given to a member of a team"),
        ({"r": {**TYPE, "tools": []}}, "a tool list needs at least one tool"),
        ({"web_r": TYPE}, "lowercase letters, digits or -"),
        ({"Researcher": TYPE}, "lowercase letters, digits or -"),
        ({"r" * 25: TYPE}, "at most 24"),
        ({"r": {**TYPE, "about": "Two\nlines."}}, "one plain sentence"),
        ({"r": {**TYPE, "about": ""}}, "one plain sentence"),
        ({"r": {"tools": ["web_search"]}}, "needs about and tools"),
        ({"r": {**TYPE, "persona": "x"}}, "needs about and tools"),
        ({"r": {**TYPE, "model": 5}}, "its model must be a name"),
        ([TYPE], "must be named types"),
    ]:
        assert words in (entry.check(bad) or ""), bad


@pytest.mark.postgres_only
async def test_a_member_type_is_saved_with_a_role_and_a_model_the_owner_has(rig, skill):  # noqa: F811
    r = await rig()
    row = await skill("Price reader")
    r.settings._worker_personas = {str(row.id): 1}
    r.settings._worker_models = ("claude-own", "other-model")
    good = {"pricer": {**TYPE, "role": "Price reader", "model": "claude-own"}}

    async def put(value):
        body = {"value": value}
        return await _send(r.app, "PUT", "/autonomy/entries/worker_member_types", headers=OWNER, json=body)

    done = await put(good)
    assert done.status_code == 200, done.text
    assert dict(r.settings.worker_member_types) == good
    for value, status, words in [
        ({"pricer": {**TYPE, "role": "Nobody"}}, 409, "Nobody is not one of your roles"),
        ({"pricer": {**TYPE, "model": "claude-other"}}, 409, "an available model from Models for tasks"),
        ({"pricer": {**TYPE, "model": "other-model"}}, 409, "an available model from Models for tasks"),
        ({"pricer": {**TYPE, "tools": ["read_file", "web_search"]}}, 400, "cannot both read private things"),
        ({"pricer": {**TYPE, "tools": ["no_such_tool"]}}, 400, "there is no such tool"),
    ]:
        answer = await put(value)
        assert answer.status_code == status and words in answer.json()["error"], answer.text
        assert dict(r.settings.worker_member_types) == good
    r.settings._worker_personas = {}  # a type saved before its role was withdrawn stays, and another can be added
    more = {**good, "finder": TYPE}
    assert (await put(more)).status_code == 200 and set(r.settings.worker_member_types) == {"pricer", "finder"}
    body = await _get(r, "/autonomy/team")
    [shown] = [e for e in body["entries"] if e["key"] == "worker_member_types"]
    assert (shown["kind"], shown["value"], shown["default"], body["skipped_types"]) == ("types", more, {}, {})
    assert (await put({**more, "researcher": None})).status_code == 200  # a built-in type hidden
    assert "researcher" not in worker_options.member_types(r.settings) and "finder" in r.settings.worker_member_types


def test_the_built_in_types_stand_and_the_saved_value_lies_over_them(monkeypatch):
    entry = entry_by_key("worker_member_types")
    builtin = worker_options.BUILTIN_TYPES
    assert set(builtin) == {"researcher", "builder", "analyst", "writer", "data-worker"}
    assert entry.check(builtin) is None and all("role" not in t and "model" not in t for t in builtin.values())
    settings = Settings(_env_file=None, agent_id="a")
    assert worker_options.member_types(settings) == builtin
    settings._worker_member_types = {"researcher": None, "writer": TYPE, "pricer": TYPE}
    assert entry.check(dict(settings.worker_member_types)) is None
    assert "Only a built-in type can be hidden" in entry.check({"pricer": None})
    monkeypatch.setattr(worker_options, "BUILTIN_TYPES", {**builtin, "tester": TYPE})  # built in by a later version
    shown = worker_options.member_types(settings)
    assert set(shown) == {"builder", "analyst", "writer", "data-worker", "tester", "pricer"}
    assert shown["writer"] == TYPE


@pytest.mark.postgres_only
async def test_a_saved_type_that_cannot_stand_now_is_skipped_alone(rig):  # noqa: F811
    r = await rig()
    entry = entry_by_key("worker_member_types")
    r.store._apply_entry(entry, {"finder": TYPE, "old": {**TYPE, "tools": ["no_such_tool"]}}, stored=True)
    assert dict(r.settings.worker_member_types) == {"finder": TYPE}
    body = await _get(r, "/autonomy/team")
    assert list(body["skipped_types"]) == ["old"] and "there is no such tool" in body["skipped_types"]["old"]


@pytest.mark.postgres_only
async def test_a_changed_built_in_type_that_cannot_stand_now_is_hidden_not_restored(rig):  # noqa: F811
    r = await rig()
    entry = entry_by_key("worker_member_types")
    r.store._apply_entry(entry, {"researcher": {**TYPE, "tools": ["no_such_tool"]}}, stored=True)
    assert dict(r.settings.worker_member_types) == {"researcher": None}
    assert "researcher" not in worker_options.member_types(r.settings)
    body = await _get(r, "/autonomy/team")
    assert list(body["skipped_types"]) == ["researcher"]
