"""F125: a goal's own settings of the sandbox: migration 128, the routes, and what each answers. The rules of a change
and the store are in test_sandbox_settings.py."""

from __future__ import annotations

from pathlib import Path

import pytest
from goal_routes_support import CHAN, FORBIDDEN, OWNER, PROXY, make_env, send, set_values
from sqlalchemy import CheckConstraint, text
from sqlalchemy.exc import IntegrityError
from test_goals_schema import _agent, _insert_goal

from nous import team_task
from nous.autonomy import sandbox, sandbox_files
from nous.goals import team as goal_team
from nous.storage.migrator import _split_sql_statements
from nous.storage.models import Goal

pytestmark = pytest.mark.postgres_only
MIGRATION = Path(__file__).resolve().parents[1] / "sql" / "migrations" / "128_goal_sandbox.sql"
TEAM = {
    "team": True,
    "team_size": 3,
    "tasks_per_session": 8,
    "planning_rounds": 12,
    "session_budget": 1_000_000,
    "task_token_cap": 150_000,
}


# ---- migration 128 ------------------------------------------------------------------------------------------------


async def test_it_applies_twice_and_every_goal_has_it_off(db):
    async with db.session() as s:
        for statement in _split_sql_statements(MIGRATION.read_text(encoding="utf-8")):
            await s.execute(text(statement))
        await s.commit()
    agent = _agent()
    await _insert_goal(db, agent)
    async with db.session() as s:
        row = await s.execute(
            text("SELECT sandbox, sandbox_home, sandbox_repositories FROM brain.goals WHERE agent_id = :a"),
            {"a": agent},
        )
        assert tuple(row.one()) == (False, True, [])


@pytest.mark.parametrize(
    "values",
    [
        {"sandbox": True},
        {**TEAM, "sandbox": True, "mix_private_web": True},
        {"sandbox_repositories": {"a": 1}},
        {"sandbox_repositories": [f"a/b{n}" for n in range(201)]},
        {"sandbox_repositories": ["o/a"], "sandbox_merge": ["o/b"]},
        {"sandbox_repositories": ["o/a"], "sandbox_merge": "o/a"},
    ],
)
async def test_what_the_database_refuses(db, values):
    agent = _agent()
    await _insert_goal(db, agent)
    with pytest.raises(IntegrityError, match="chk_goals_sandbox"):
        async with db.session() as s:
            await s.execute(Goal.__table__.update().where(Goal.agent_id == agent).values(**values))


async def test_migration_144_applies_twice(db):
    merge = MIGRATION.with_name("144_goal_sandbox_merge.sql").read_text(encoding="utf-8")
    async with db.session() as s:
        for _ in range(2):
            for statement in _split_sql_statements(merge):
                await s.execute(text(statement))
        await s.commit()
    agent = _agent()
    await _insert_goal(db, agent)
    async with db.session() as s:
        await s.execute(
            Goal.__table__.update()
            .where(Goal.agent_id == agent)
            .values(sandbox_repositories=["o/a", "o/b"], sandbox_merge=["o/a"])
        )
        row = await s.execute(text("SELECT sandbox_merge FROM brain.goals WHERE agent_id = :a"), {"a": agent})
        assert row.scalar_one() == ["o/a"]


async def test_migration_148_applies_twice_and_a_goal_makes_at_most_three(db):
    made = MIGRATION.with_name("148_goal_made_repositories.sql").read_text(encoding="utf-8")
    async with db.session() as s:
        for _ in range(2):
            for statement in _split_sql_statements(made):
                await s.execute(text(statement))
        await s.commit()
    agent = _agent()
    await _insert_goal(db, agent)
    async with db.session() as s:
        read = text("SELECT sandbox_make, sandbox_made FROM brain.goals WHERE agent_id = :a")
        row = await s.execute(read, {"a": agent})
        assert tuple(row.one()) == (None, [])  # every goal follows the Team tab
        # A made name need not stay listed: the owner may remove it, and it still counts.
        three = ["o/a", "o/b", "o/c"]
        await s.execute(Goal.__table__.update().where(Goal.agent_id == agent).values(sandbox_made=three))
        await s.commit()
    for bad in (["o/a", "o/b", "o/c", "o/d"], {"o/a": 1}):
        with pytest.raises(IntegrityError, match="chk_goals_sandbox_made"):
            async with db.session() as s:
                await s.execute(Goal.__table__.update().where(Goal.agent_id == agent).values(sandbox_made=bad))


def test_the_model_names_the_check():
    names = {c.name for c in Goal.__table__.constraints if isinstance(c, CheckConstraint)}
    assert "chk_goals_sandbox" in names


# ---- the routes ---------------------------------------------------------------------------------------------------


@pytest.fixture
def env(db, monkeypatch):
    """The goal routes with teams on."""
    monkeypatch.setattr(goal_team, "off", lambda settings: None)
    made = make_env(db)
    made.settings._coordinator_mode = "on"
    made.settings._box_mode = "on"
    monkeypatch.setattr(team_task, "_box_start", object())
    return made


NEW = {"title": "T", "objective": "o", "done_when": "d", "origin_channel": CHAN}
BODY = {"on": True, "home_open": False, "repositories": ["a/b"]}


async def _made(env, **over):
    answer = await env.call("POST", "/goals", json={**NEW, "team": True, **over})
    assert answer.status_code == 201, answer.text
    return answer.json()


NONE = {"on": False, "home_open": True, "repositories": []}


async def _change(env, ref, was=NONE, **body):
    return await env.call("PUT", f"/goals/{ref}/sandbox", json={**body, "was": was})


async def test_a_goal_with_a_team_says_what_it_has_and_one_without_says_nothing(env):
    made = await _made(env)
    assert made["sandbox"] == {
        "installed": True,
        "on": True,
        "label": sandbox.GOAL_LABEL,
        "says": sandbox.ON_SENTENCE,
        "allowed": False,
        "net": "open",
        "allow": [],
        "sites": {"reached": {}, "refused": {}},
        "home_open": True,
        "repositories": [],
        "merge": [],
        "make_repositories": None,
        "make_default": True,
        "made": [],
        "account": None,
        "can_edit": True,
    }
    plain = await env.call("POST", "/goals", json=NEW)
    assert "sandbox" not in plain.json()


async def test_a_new_goal_with_it(env):
    made = await _made(env, sandbox=BODY)
    assert {key: made["sandbox"][key] for key in ("allowed", "home_open", "repositories")} == {
        "allowed": True,
        "home_open": False,
        "repositories": ["a/b"],
    }
    [row] = [row for row in made["journal"] if row["text"].startswith("Sandbox")]
    assert row["evidence"] == ["via:owner"]
    only = await _made(env, sandbox={"on": True})
    assert only["sandbox"]["home_open"] is True and only["sandbox"]["repositories"] == []
    none = await _made(env, sandbox={"on": False})
    assert none["sandbox"]["allowed"] is False
    assert not [row for row in none["journal"] if row["text"].startswith("Sandbox")]
    refused = await env.call("POST", "/goals", json={**NEW, "sandbox": BODY})
    assert refused.status_code == 409 and refused.json()["error"] == sandbox.NO_TEAM
    for bad in ({"on": "yes"}, {}, {"on": True, "confirm": True}, {"on": True, "repositories": "a/b"}):
        answer = await env.call("POST", "/goals", json={**NEW, "team": True, "sandbox": bad})
        assert answer.status_code == 400, bad


async def test_a_change_is_asked_about_then_made_and_answered_with_the_goal(env):
    ref = (await _made(env))["ref"]
    asked = await _change(env, ref, **BODY)
    assert asked.status_code == 409 and asked.json()["needs_confirm"] is True
    assert asked.json()["error"].startswith(sandbox.ON_SENTENCE) and "a/b" in asked.json()["error"]
    assert (await env.call("GET", f"/goals/{ref}")).json()["sandbox"]["allowed"] is False
    done = await _change(env, ref, **BODY, confirm=True)
    assert done.status_code == 200 and done.json()["sandbox"]["allowed"] is True and done.json()["ref"] == ref
    journal = done.json()["journal"]
    assert journal[0]["text"].startswith("Sandbox: ") and journal[0]["evidence"] == ["via:owner"]
    late = await _change(env, ref, **{**BODY, "on": False})
    assert late.status_code == 409 and "changed since the page was read" in late.json()["error"]
    assert "needs_confirm" not in late.json()
    off = await _change(env, ref, was=BODY, **{**BODY, "on": False})
    assert off.status_code == 200 and off.json()["sandbox"]["repositories"] == ["a/b"]


async def test_merging_is_part_of_the_body_and_of_what_the_page_saw(env):
    ref = (await _made(env))["ref"]
    merging = {**BODY, "merge": ["a/b"]}
    asked = await _change(env, ref, **merging)
    assert asked.status_code == 409 and "pull request in a/b" in asked.json()["error"]
    done = await _change(env, ref, **merging, confirm=True)
    assert done.status_code == 200 and done.json()["sandbox"]["merge"] == ["a/b"]
    stale = await _change(env, ref, was=BODY, **BODY)  # a page that did not see the merge entry
    assert stale.status_code == 409 and "changed since the page was read" in stale.json()["error"]
    gone = await _change(env, ref, was=merging, **BODY)
    assert gone.status_code == 200 and gone.json()["sandbox"]["merge"] == []
    outside = await _change(env, ref, was=BODY, **{**BODY, "merge": ["c/d"]}, confirm=True)
    assert outside.status_code == 409 and outside.json()["error"] == sandbox.MERGE_OUTSIDE
    new = await env.call("POST", "/goals", json={**NEW, "team": True, "sandbox": merging})
    assert new.status_code == 409 and new.json()["error"] == sandbox.MERGE_LATER


async def test_its_team_making_repositories_follows_the_team_tab_unless_the_page_says(env, monkeypatch):
    monkeypatch.setattr(sandbox_files, "relay_login", lambda parts: "nous-bot")
    ref = (await _made(env))["ref"]
    told = (await env.call("GET", f"/goals/{ref}")).json()["sandbox"]
    assert (told["make_repositories"], told["make_default"], told["account"]) == (None, True, "nous-bot")
    asked = await _change(env, ref, **{**NONE, "on": True}, make_repositories=True)
    assert asked.status_code == 409 and asked.json()["needs_confirm"] is True
    assert "3 private repositories" in asked.json()["error"]
    done = await _change(env, ref, **{**NONE, "on": True}, make_repositories=True, confirm=True)
    assert done.status_code == 200 and done.json()["sandbox"]["make_repositories"] is True
    assert "its team may make repositories" in done.json()["journal"][0]["text"]
    on = {**NONE, "on": True, "make_repositories": True}
    stale = await _change(env, ref, was={**NONE, "on": True}, **{**on, "make_repositories": False})
    assert stale.status_code == 409 and "changed since the page was read" in stale.json()["error"]
    back = await _change(env, ref, was=on, **{**on, "make_repositories": None})
    assert back.status_code == 200 and back.json()["sandbox"]["make_repositories"] is None
    env.settings._team_repositories_mode = "off"
    assert (await env.call("GET", f"/goals/{ref}")).json()["sandbox"]["make_default"] is False
    made = {**NEW, "team": True, "sandbox": {"on": True, "make_repositories": True}}
    new = await env.call("POST", "/goals", json=made)
    assert new.status_code == 409 and new.json()["error"] == sandbox.MAKE_LATER


async def test_what_its_team_made_is_shown_and_no_part_of_a_change(env):
    ref = (await _made(env))["ref"]
    goal = await env.store.get(ref)
    await set_values(env.store, goal, sandbox_made=["o/site"])
    assert (await env.call("GET", f"/goals/{ref}")).json()["sandbox"]["made"] == ["o/site"]
    done = await _change(env, ref, **BODY, confirm=True)  # the page's was has no made: it is not compared
    assert done.status_code == 200 and done.json()["sandbox"]["made"] == ["o/site"]


async def test_a_body_is_whole_or_refused(env):
    ref = (await _made(env))["ref"]
    for missing in BODY:
        assert (await _change(env, ref, **{k: v for k, v in BODY.items() if k != missing})).status_code == 400, missing
    for over in (
        {"on": "true"},
        {"home_open": 1},
        {"repositories": "a/b"},
        {"repositories": [1]},
        {"repositories": ["a" * 201]},
        {"confirm": "yes"},
        {"more": 1},
        {"was": None},
        {"was": {"on": True, "home_open": True}},
        {"was": {**NONE, "confirm": True}},
    ):
        assert (await _change(env, ref, **{**BODY, **over})).status_code == 400, over
    assert (await env.call("PUT", f"/goals/{ref}/sandbox", json=BODY)).status_code == 400
    wrong = await _change(env, ref, **{**BODY, "repositories": ["name"]}, confirm=True)
    assert wrong.status_code == 409 and "owner/name" in wrong.json()["error"]


async def test_only_the_owner_changes_it(env):
    ref = (await _made(env))["ref"]
    path = f"/goals/{ref}/sandbox"
    body = {**BODY, "was": NONE, "confirm": True}
    for headers in ({}, {"X-Nous-Owner-Secret": "other"}):
        answer = await send(env.app, "PUT", path, headers=headers, json=body)
        assert answer.status_code == 403 and answer.json() == FORBIDDEN
    for headers, was, via in ((OWNER, NONE, "owner"), (PROXY, BODY, "proxy")):
        answer = await send(
            env.app, "PUT", path, headers=headers, json={**was, **body, "was": was, "on": via == "owner"}
        )
        assert answer.status_code == 200
        assert answer.json()["journal"][0]["evidence"] == [f"via:{via}"]


async def test_which_goal(env, db):
    assert (await _change(env, "G-99999999", **BODY)).status_code == 404
    other = make_env(db)
    made = await _made(env)
    assert (await _change(other, made["id"], **BODY)).status_code == 404
    goal = await env.store.get(made["id"])
    await set_values(env.store, goal, state="cancelled")
    answer = await _change(env, made["ref"], **BODY, confirm=True)
    assert answer.status_code == 409 and "is finished" in answer.json()["error"]
    assert (await env.call("GET", f"/goals/{made['ref']}")).json()["sandbox"]["can_edit"] is False
    assert (await _change(make_env(db, enabled=False), "G-0001", **BODY)).status_code == 503


async def test_the_form_is_told_whether_the_server_has_it_and_whether_it_is_on(env, monkeypatch):
    async def told():
        return (await env.call("GET", "/goals/options")).json()["team"]["sandbox"]

    words = {"label": sandbox.GOAL_LABEL, "says": sandbox.ON_SENTENCE}
    assert await told() == {"installed": True, "on": True, **words}
    env.settings._box_mode = "off"
    monkeypatch.setattr(team_task, "_box_start", None)
    assert await told() == {"installed": False, "on": False, **words}


async def test_each_shape_has_exactly_the_fields_the_screen_reads(env):
    source = (Path(__file__).resolve().parents[1] / "dashboard-app/src/lib/goals.ts").read_text(encoding="utf-8")

    def fields(name: str) -> set[str]:
        head = source.index(f"export interface {name} ")
        body = source[source.index("{", head) + 1 : source.index("\n}", head)]
        return {line.split(":")[0].strip().rstrip("?") for line in body.splitlines() if ":" in line and "*" not in line}

    made = await _made(env)
    told = (await env.call("GET", "/goals/options")).json()["team"]["sandbox"]
    assert set(told) == fields("SandboxWords")
    assert set(made["sandbox"]) == fields("SandboxWords") | fields("GoalSandbox")


async def test_goal_internet_default_validation_and_journal(env):
    env.settings._box_net_default = "off"
    made = await _made(env, sandbox=BODY)
    assert made["sandbox"]["net"] == "off"
    old = {**BODY, "net": "off"}
    for bad in ({"net": "unknown"}, {"allow": ["*bad.org"]}, {"allow": ["x.test"] * 201}):
        resp = await _change(env, made["ref"], was=old, **{**old, **bad})
        assert resp.status_code in (400, 409)
    done = await _change(env, made["ref"], was=old, **BODY, net="allowlist", allow=["pypi.org", "*.hf.co"])
    assert done.status_code == 200, done.text
    assert "internet: only these sites (2)" in done.json()["journal"][0]["text"]
    assert done.json()["sandbox"]["allow"] == ["pypi.org", "*.hf.co"]
