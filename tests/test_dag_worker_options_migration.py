"""Migration 126 (F123): dag_nodes.worker_options, one nullable column. The file matches the ORM model."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB

from nous.storage.migrator import _split_sql_statements
from nous.storage.models import DAGNode

MIGRATION = Path(__file__).resolve().parents[1] / "sql" / "migrations" / "126_dag_node_worker_options.sql"


def test_the_migration_adds_one_nullable_column_and_nothing_else():
    sql = MIGRATION.read_text(encoding="utf-8")
    [statement] = _split_sql_statements(sql)
    code = " ".join(line for line in statement.splitlines() if not line.lstrip().startswith("--")).split()
    assert " ".join(code) == "ALTER TABLE nous_system.dag_nodes ADD COLUMN IF NOT EXISTS worker_options JSONB"
    assert "/*" not in sql and "$$" not in sql and not re.search(r"(?<!:):[A-Za-z_]", " ".join(code))
    assert all(";" not in line for line in sql.splitlines() if line.lstrip().startswith("--"))


def test_the_model_stores_none_as_null():
    column = DAGNode.__table__.c.worker_options
    assert column.nullable and isinstance(column.type, JSONB) and column.type.none_as_null
    assert column.server_default is None and column.default is None


@pytest.mark.postgres_only
async def test_the_column_is_there_and_the_migration_is_idempotent(db):
    async with db.engine.begin() as conn:
        for _ in range(2):
            for statement in _split_sql_statements(MIGRATION.read_text(encoding="utf-8")):
                await conn.execute(text(statement))
        row = (
            await conn.execute(
                text(
                    "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_schema = 'nous_system' AND table_name = 'dag_nodes' AND column_name = 'worker_options'"
                )
            )
        ).one()
    assert tuple(row) == ("jsonb", "YES", None)
