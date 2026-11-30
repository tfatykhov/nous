"""Migration 127: what the database holds of a goal's team by itself, and that the ORM names the same checks."""

from __future__ import annotations

import ast
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import CheckConstraint, text
from sqlalchemy.exc import IntegrityError
from test_goals_schema import _agent, _insert_goal, _insert_session, _refused

from nous.storage.migrator import _split_sql_statements
from nous.storage.models import Goal, GoalSession, TeamCheck, TeamMessage, TeamTask

MIGRATION = Path(__file__).resolve().parents[1] / "sql" / "migrations" / "127_goal_teams.sql"
TEAM = {
    "team": True,
    "team_size": 3,
    "tasks_per_session": 8,
    "planning_rounds": 12,
    "session_budget": 1_000_000,
    "task_token_cap": 150_000,
}
TABLES = {"team_tasks": TeamTask, "team_messages": TeamMessage, "team_checks": TeamCheck}


async def _session(db, agent: str, goal_id: uuid.UUID) -> uuid.UUID:
    await _insert_session(db, agent, goal_id, 1)
    async with db.session() as s:
        found = await s.execute(text("SELECT id FROM brain.goal_sessions WHERE goal_id = :g"), {"g": goal_id})
        return found.scalar_one()


async def _task(db, agent: str, goal_id: uuid.UUID, session_id: uuid.UUID, n: int, **over) -> None:
    values = {
        "agent_id": agent,
        "goal_id": goal_id,
        "session_id": session_id,
        "root_id": uuid.uuid4(),
        "n": n,
        "assign_key": f"1:{n}",
        "member": "Researcher 1",
        "side": "out",
        "title": "Read about the tool",
        "brief": "Find what it costs",
        "done_when": "The price is known",
        "model": "claude-x",
        "tools": '["web_search"]',
        "token_cap": 150_000,
        "text_hash": "h",
        "run_id": uuid.uuid4(),
        **over,
    }
    params = ", ".join("CAST(:tools AS JSONB)" if name == "tools" else f":{name}" for name in values)
    async with db.session() as s:
        await s.execute(text(f"INSERT INTO brain.team_tasks ({', '.join(values)}) VALUES ({params})"), values)
        await s.commit()


def test_the_migration_grants_nothing_and_holds_no_semicolon_in_a_comment():
    sql = MIGRATION.read_text(encoding="utf-8")
    statements = _split_sql_statements(sql)
    assert all(re.match(r"(ALTER TABLE|CREATE TABLE IF NOT EXISTS|CREATE INDEX IF NOT EXISTS) ", s) for s in statements)
    code = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    for word in ("GRANT", "REVOKE", "OWNER", "ROLE", "AUTHORIZATION", "UPDATE", "DELETE", "INSERT"):
        assert not re.search(rf"\b{word}\b", re.sub(r"'[^']*'", "", code).upper()), word
    assert all(";" not in line for line in sql.splitlines() if line.lstrip().startswith("--"))
    added = set(re.findall(r"ADD CONSTRAINT (\w+)", code))
    assert added == {"chk_goals_team", "chk_goals_team_mode"}
    assert added <= set(re.findall(r"DROP CONSTRAINT IF EXISTS (\w+)", code))


def test_every_table_is_scoped_to_its_agent_and_the_task_rows_hold_what_a_log_line_needs():
    for model in TABLES.values():
        assert not model.__table__.c.agent_id.nullable
    needed = {"n", "member", "title", "brief", "done_when", "tools", "inputs", "rounds", "round_at", "created_at"}
    assert needed <= set(TeamTask.__table__.c.keys())
    assert Goal.__table__.c.team.server_default is not None and GoalSession.__table__.c.team.server_default is not None


def _goal_text_writes(source: str) -> list[int]:
    """The lines that would write a goal's title or done-when: an attribute or an item of that name assigned, a dict
    or a call that names it as a value to set."""
    names = {"title", "done_when"}
    lines = []
    for node in ast.walk(ast.parse(source)):
        stored = isinstance(getattr(node, "ctx", None), ast.Store)
        if isinstance(node, ast.Attribute) and stored and node.attr in names:
            lines.append(node.lineno)
        elif isinstance(node, ast.Subscript) and stored and getattr(node.slice, "value", None) in names:
            lines.append(node.lineno)
        elif isinstance(node, ast.Dict) and any(getattr(key, "value", None) in names for key in node.keys):
            lines.append(node.lineno)
        elif isinstance(node, ast.Call) and any(k.arg in names for k in node.keywords):
            if getattr(node.func, "attr", getattr(node.func, "id", "")) in {"values", "dict", "Goal", "set_"}:
                lines.append(node.lineno)
    return lines


def test_a_goals_title_and_done_when_have_no_writer_after_create():
    """The check of a task covers both, read from the goal's row: nothing may change them under a task that waits."""
    for planted in ("g.title = 1", "v['done_when'] = 1", "{'title': 1}", "update(Goal).values(done_when=1)"):
        assert _goal_text_writes(planted) == [1], planted
    root = Path(__file__).resolve().parents[1]
    for path in sorted((root / "nous" / "goals").glob("*.py")):
        source = path.read_text(encoding="utf-8")
        found = _goal_text_writes(source)
        if path.name == "store.py":
            create = next(n for n in ast.walk(ast.parse(source)) if getattr(n, "name", None) == "create")
            found = [line for line in found if not create.lineno <= line <= create.end_lineno]
        assert found == [], path.name
    update = re.compile(r"update\s+(brain\.)?goals\b", re.IGNORECASE)
    rewrites = re.compile(r"update\s+brain\.goals\s+set[^;]*\b(title|done_when)\b", re.IGNORECASE)
    writer = re.compile(r"\b(update|sa_update|insert|delete)\(\s*Goal\s*[,)]")
    for path in sorted((root / "nous").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        assert not update.search(source), path
        if path.parent.name != "goals":
            assert not writer.search(source), path  # only the package itself writes a goal
    for path in sorted((root / "sql" / "migrations").glob("*.sql")):
        assert not rewrites.search(path.read_text(encoding="utf-8")), path


@pytest.mark.postgres_only
async def test_the_columns_are_the_models_columns(db):
    async with db.session() as s:
        for name, model in {**TABLES, "goals": Goal, "goal_sessions": GoalSession}.items():
            found = await s.execute(
                text(
                    "SELECT column_name, is_nullable FROM information_schema.columns "
                    "WHERE table_schema = 'brain' AND table_name = :t"
                ),
                {"t": name},
            )
            got = {row.column_name: row.is_nullable == "YES" for row in found}
            assert got == {c.name: c.nullable for c in model.__table__.c}, name


@pytest.mark.postgres_only
async def test_the_database_has_the_checks_the_orm_names(db):
    named = {
        c.name
        for model in (*TABLES.values(), Goal)
        for c in model.__table__.constraints
        if isinstance(c, CheckConstraint) and "team" in str(c.name)
    }
    async with db.session() as s:
        found = set((await s.execute(text("SELECT conname FROM pg_constraint WHERE contype = 'c'"))).scalars())
    assert named and named <= found


@pytest.mark.postgres_only
async def test_a_goal_is_without_a_team_by_default_and_a_team_needs_its_five_numbers_in_range(db):
    agent = _agent()
    plain = await _insert_goal(db, agent)
    async with db.session() as s:
        row = (
            await s.execute(
                text("SELECT team, team_size, session_budget, mix_private_web FROM brain.goals WHERE id = :i"),
                {"i": plain},
            )
        ).one()
    assert tuple(row) == (False, None, None, False)
    await _insert_goal(db, agent, **TEAM)
    for name in TEAM:
        if name != "team":
            await _refused(db, agent, **{**TEAM, name: None})
    for name, bad in (
        ("team_size", (0, 7)),
        ("tasks_per_session", (0, 25)),
        ("planning_rounds", (1, 41)),
        ("session_budget", (99_999, 5_000_001)),
        ("task_token_cap", (19_999, 500_001)),
    ):
        for value in bad:
            await _refused(db, agent, **{**TEAM, name: value})
    await _refused(db, agent, **TEAM, mode="commands", mode_hours=1)


@pytest.mark.postgres_only
async def test_a_task_has_a_run_or_says_why_not_and_its_key_is_used_once(db):
    agent = _agent()
    goal_id = await _insert_goal(db, agent, **TEAM)
    session_id = await _session(db, agent, goal_id)
    await _task(db, agent, goal_id, session_id, 1)
    await _task(db, agent, goal_id, session_id, 2, run_id=None, not_started="found")
    for over in (
        {"run_id": None},
        {"not_started": "found"},
        {"run_id": None, "not_started": "later"},
        {"assign_key": "1:1"},
        {"side": "both"},
        {"brief": ""},
        {"tools": "{}"},
    ):
        with pytest.raises(IntegrityError):
            await _task(db, agent, goal_id, session_id, 3, **over)
    with pytest.raises(IntegrityError):
        await _task(db, agent, goal_id, session_id, 1, assign_key="9:9")


@pytest.mark.postgres_only
async def test_the_migration_applies_again_with_no_change(db):
    agent = _agent()
    team, plain = await _insert_goal(db, agent, **TEAM), await _insert_goal(db, agent)
    async with db.session() as s:
        for statement in _split_sql_statements(MIGRATION.read_text(encoding="utf-8")):
            await s.execute(text(statement))
        await s.commit()
        rows = await s.execute(text("SELECT id, team FROM brain.goals WHERE id IN (:a, :b)"), {"a": team, "b": plain})
        assert dict(rows.all()) == {team: True, plain: False}
