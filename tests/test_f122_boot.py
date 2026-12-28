"""Disposable PG17 only. No connection to the configured developer database."""

import hashlib
import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from test_fact_writes_fail_closed import ANCHOR, UPDATE_NEW, _vec

from nous import main
from nous.api.execution_context import ExecutionContext
from nous.api.models import ApiResponse
from nous.config import Settings
from nous.llm.router import Router
from nous.storage.models import Fact

IMAGE = "pgvector/pgvector:pg17"
TOOLS = "learn_fact,recall_deep,web_search,web_fetch,schedule_task,list_tasks,cancel_task"


@pytest.fixture(scope="module")
def cluster():
    if (
        not shutil.which("docker")
        or subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode
    ):
        pytest.skip("requires local Docker with the PG17 vector image")
    password = secrets.token_hex(24)
    db = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "-d",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_USER=nous",
            "-p",
            "127.0.0.1::5432",
            IMAGE,
        ],
        text=True,
        env={**os.environ, "POSTGRES_PASSWORD": password},
    ).strip()
    try:
        port = int(subprocess.check_output(["docker", "port", db, "5432/tcp"], text=True).split(":")[-1])
        for _ in range(100):
            if not subprocess.run(
                ["docker", "exec", db, "pg_isready", "-U", "nous", "-h", "127.0.0.1"], capture_output=True
            ).returncode:
                break
            time.sleep(0.1)
        else:
            pytest.fail("Test Postgres did not start")

        def sql(database, code):
            subprocess.run(
                ["docker", "exec", "-i", db, "psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-U", "nous", "-d", database],
                input=code,
                text=True,
                check=True,
            )

        login = secrets.token_hex(24)
        sql("nous", f"CREATE ROLE nous_member_app LOGIN PASSWORD '{login}'; CREATE DATABASE nous_member;")
        base = Path("sql/init.sql").read_text() + "\n" + Path("sql/seed.sql").read_text()
        sql("nous", base)
        sql(
            "nous_member",
            "CREATE EXTENSION vector; GRANT CREATE ON SCHEMA public TO nous_member_app;"
            "GRANT CREATE ON DATABASE nous_member TO nous_member_app; SET ROLE nous_member_app;\n" + base,
        )
        yield port, password, login
    finally:
        subprocess.run(["docker", "rm", "-f", db], check=True, capture_output=True)


@pytest.fixture
def instances(cluster, tmp_path, mock_embeddings, monkeypatch):
    port, password, login = cluster
    monkeypatch.setattr(main.Rebuild, "load", AsyncMock(return_value=mock_embeddings))
    reply = ApiResponse(
        content=[{"type": "text", "text": "A quiet morning."}],
        stop_reason="end_turn",
        usage={"input_tokens": 5, "output_tokens": 4},
    )
    monkeypatch.setattr(Router, "call", AsyncMock(return_value=reply))
    monkeypatch.setattr(Router, "call_streaming_aggregated", AsyncMock(return_value=reply))

    def instance(member):
        return Settings(
            _env_file=None,
            DB_HOST="127.0.0.1",
            DB_PORT=port,
            DB_USER="nous_member_app" if member else "nous",
            DB_NAME="nous_member" if member else "nous",
            DB_PASSWORD=login if member else password,
            member_mode=member,
            tool_allowlist=TOOLS if member else "",
            member_chat_secret_sha256=hashlib.sha256(secrets.token_bytes(32)).hexdigest(),
            workspace_dir=str(tmp_path / ("member" if member else "owner")),
            identity_prompt="Member test identity" if member else "Owner test identity",
            api_backend="httpx",
            ANTHROPIC_API_KEY="invented",
            critic_enabled=False,
            heartbeat_enabled=False,
        )

    return instance(False), instance(True)


async def test_seeded_start_and_full_registry(instances):
    owner, member = instances
    full = await main.create_components(owner)
    try:
        from nous.api.email_tools import register_email_tools
        from nous.api.read_email import register_read_email
        from nous.api.tools import register_heartbeat_tools
        from nous.browser.tools import register_browser_tools

        registry = full["dispatcher"]
        register_heartbeat_tools(registry, None)
        register_email_tools(registry, owner)
        register_read_email(registry, owner)
        register_browser_tools(registry, owner)
        names = {tool["name"] for tool in registry.tool_definitions()}
        # These depend on external sockets, a second DB role or a connected service.
        names.update({"box_run", "box_keep", "db_query", "mcp__home__other"})
        assert {"bash", "spawn_task", "run_python", "read_file", "write_file"} <= names
    finally:
        await main.shutdown_components(full)

    c = await main.create_components(member)
    try:
        assert await c["identity_manager"].is_initiated()
        assert member.episode_summary_enabled and member.fact_extraction_enabled
        assert not any(
            (
                member.goals_enabled,
                member.mcp_enabled,
                member.a2ui_enabled,
                member.heartbeat_enabled,
                member.programmatic_tools_enabled,
                member.dag_enabled,
            )
        )
        async with c["database"].session() as session:
            assert await session.scalar(text("SELECT count(*) FROM nous_system.schema_migrations")) > 0
        dispatcher = c["dispatcher"]
        assert {tool["name"] for tool in dispatcher.tool_definitions()} == member.tool_allowlist
        for name in names - member.tool_allowlist:
            assert not dispatcher.is_registered(name)
            for kind in ("interactive", "scheduled", "subtask"):
                _, failed = await dispatcher.dispatch(name, {}, context=ExecutionContext(kind=kind))
                assert failed, (kind, name)

        extra = AsyncMock()
        extras = {
            name: ({"name": name, "input_schema": {"type": "object"}}, extra)
            for name in ("bash", "submit_final_report")
        }
        assert set(dispatcher.filter_extras(extras)) == {"submit_final_report"}
        reply, _, _ = await c["runner"].run_turn("test", "How is the morning?", extra_tools={"bash": extras["bash"]})
        assert reply == "A quiet morning."
        payload = Router.call.await_args.args[0]
        assert "Member test identity" in str(payload["system"])
        assert payload["tools"] and not payload.get("mcp_servers")
        assert all(t["name"] in member.tool_allowlist and t.get("type", "custom") == "custom" for t in payload["tools"])
        extra.assert_not_awaited()
    finally:
        await main.shutdown_components(c)


async def test_wrong_destination_and_identity_refused_before_migrations(instances):
    owner, member = instances
    with pytest.raises(ValueError, match="identity|IDENTITY"):
        await main.create_components(member.model_copy(update={"identity_prompt": " "}))
    with pytest.raises(ValueError, match="nous_member"):
        await main.create_components(
            member.model_copy(
                update={
                    "db_name": owner.db_name,
                    "db_user": owner.db_user,
                    "db_password": owner.db_password,
                }
            )
        )


async def test_missing_seed_refused(instances):
    from nous.storage.database import Database

    _, member = instances
    database = Database(member)
    try:
        async with database.engine.begin() as conn:
            # Hide one required seed row for this transaction only.
            await conn.execute(text("DELETE FROM nous_system.frames WHERE id = 'debug'"))
            session = database.session_factory(bind=conn)
            database.session = lambda: session
            with pytest.raises(ValueError, match="seed"):
                await main._prepare_member(database, member)
            await conn.rollback()
    finally:
        await database.disconnect()


async def test_corrected_fact_replaces_previous_value(instances, monkeypatch):
    _, member = instances
    c = await main.create_components(member)
    try:
        facts = c["heart"].facts
        monkeypatch.setattr(facts, "_classify_fact_pair", AsyncMock(return_value=UPDATE_NEW))
        monkeypatch.setattr(facts.embeddings, "embed", AsyncMock(side_effect=[ANCHOR, _vec(0.9)]))
        subject = "porch lamp color"
        for color in ("blue", "green"):
            result, failed = await c["dispatcher"].dispatch(
                "learn_fact",
                {
                    "content": f"The small lamp above the front porch now shines {color} every evening.",
                    "subject": subject,
                    "category": "technical",
                },
            )
            assert not failed and "Fact learned" in result, result
        async with c["database"].session() as session:
            rows = (await session.scalars(select(Fact).where(Fact.subject == subject))).all()
            old, new = sorted(rows, key=lambda row: row.content)
            assert not old.active and old.superseded_by == new.id and new.active
    finally:
        await main.shutdown_components(c)
