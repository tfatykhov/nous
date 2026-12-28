"""Disposable PG17 only. No connection to the configured developer database."""

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock

import asyncpg
import pytest
from sqlalchemy import select, text
from test_fact_writes_fail_closed import ANCHOR, UPDATE_NEW, _vec

from nous import main, sharing
from nous.api.execution_context import ExecutionContext
from nous.api.models import ApiResponse
from nous.config import Settings
from nous.llm.router import Router
from nous.storage.database import Database
from nous.storage.migrator import run_migrations
from nous.storage.models import Fact

IMAGE = "pgvector/pgvector:pg17"
TOOLS = "learn_fact,recall_deep,web_search,web_fetch,schedule_task,list_tasks,cancel_task"


@pytest.fixture(scope="module")
def empty_cluster():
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

        yield db, port, password
    finally:
        subprocess.run(["docker", "rm", "-f", db], check=True, capture_output=True)


@pytest.fixture(scope="module")
async def roles(empty_cluster):
    db, port, _ = empty_cluster
    credentials = {f"NOUS_{name}_DB_PASSWORD": secrets.token_hex(24) for name in ("APP", "SCORER", "READER")}
    login = secrets.token_hex(24)
    sql = ["docker", "exec", "-i"]
    for key in credentials:
        sql.extend(["-e", key])
    sql.extend([db, "psql", "-Xq", "-U", "nous", "-d", "nous", "-v", "ON_ERROR_STOP=1"])
    base = Path("sql/init.sql").read_text() + "\n" + Path("sql/seed.sql").read_text()
    subprocess.run(sql, input=base, text=True, check=True)
    bootstrap = Database(
        Settings(
            _env_file=None,
            DB_HOST="127.0.0.1",
            DB_PORT=port,
            DB_USER="nous",
            DB_NAME="nous",
            DB_PASSWORD=empty_cluster[2],
        )
    )
    try:
        await run_migrations(bootstrap.engine)
    finally:
        await bootstrap.disconnect()
    subprocess.run(
        sql,
        input=Path("scripts/ops/db_roles.sql").read_text(),
        text=True,
        env={**os.environ, **credentials},
        check=True,
    )
    subprocess.run(
        ["scripts/ops/member_db.sh", "init", db], env={**os.environ, "MEMBER_DB_PASSWORD": login}, check=True
    )
    return {
        "nous_member_app": login,
        **{f"nous_{name}": credentials[f"NOUS_{name.upper()}_DB_PASSWORD"] for name in ("app", "scorer", "reader")},
    }


@pytest.fixture(scope="module")
def cluster(empty_cluster, roles):
    return empty_cluster[1], roles["nous_app"], roles["nous_member_app"]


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
            DB_USER="nous_member_app" if member else "nous_app",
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
            assert await session.scalar(text("SELECT to_regclass('nous_system.member_sharing')")) is None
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


async def test_operator_and_tcp_connections(empty_cluster, roles, instances):
    db, port, _ = empty_cluster
    _, member = instances
    c = await main.create_components(member)
    await main.shutdown_components(c)
    for action in ("finish", "check"):
        subprocess.run(["scripts/ops/member_db.sh", action, db], check=True)
    for role, password in roles.items():
        own, other = ("nous_member", "nous") if role == "nous_member_app" else ("nous", "nous_member")
        args = dict(host="127.0.0.1", port=port, user=role, password=password)
        connection = await asyncpg.connect(database=own, **args)
        try:
            assert await connection.fetchval("SELECT current_database()") == own
        finally:
            await connection.close()
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await asyncpg.connect(database=other, **args)


async def test_owner_markers_never_enter_member_chat(instances, monkeypatch, tmp_path):
    from copy import deepcopy

    import httpx
    from f099_support import say, use

    from nous.brain.schemas import ReasonInput, RecordInput
    from nous.events import Event
    from nous.heart.schemas import EpisodeInput, FactInput

    owner, member = instances
    from nous.storage.models import MemberSharing

    folder = tmp_path / "sharing"
    folder.mkdir()
    monkeypatch.setattr(sharing, "DIRECTORY", folder)
    monkeypatch.setattr(sharing, "enabled", lambda settings: not settings.member_mode)
    approved = "The lantern is blue. " + secrets.token_hex(8)
    fact, decision, episode, filename, contents = [secrets.token_hex(12) for _ in range(5)]
    markers = (fact, decision, episode, filename, contents)
    requests = []
    query = "What did we decide about the garden lantern?"

    async def model(payload, **kwargs):
        requests.append(deepcopy(payload))
        if (payload.get("tool_choice") or {}).get("name") == "store_reflection":
            block = use(
                "store_reflection", patterns=[], lessons=[], connections=[], gaps=[], facts=[], summary="Quiet."
            )
        elif any(t.get("name") == "recall_deep" for t in payload.get("tools", [])):
            last = payload["messages"][-1]["content"]
            if "tool_result" in str(last):
                block = say("I checked the garden notes.")
            else:
                block = use("recall_deep", query=query, hours=24)
        else:
            block = say("Quiet.")
        return ApiResponse(
            content=[block],
            stop_reason="tool_use" if block["type"] == "tool_use" else "end_turn",
            usage={"input_tokens": 10, "output_tokens": 8},
        )

    monkeypatch.setattr(Router, "call", AsyncMock(side_effect=model))

    async def sleep(c):
        start = len(requests)
        handler = c["sleep_handler"]
        emitted = AsyncMock(wraps=handler._bus.emit)
        with monkeypatch.context() as patch:
            patch.setattr(handler._bus, "emit", emitted)
            await handler._run_sleep(Event(type="sleep_started", agent_id="system", data={}))
        completed = [call.args[0] for call in emitted.await_args_list if call.args[0].type == "sleep_completed"]
        assert "reflect" in completed[0].data["phases_completed"]
        assert any((p.get("tool_choice") or {}).get("name") == "store_reflection" for p in requests[start:])

    async def chat(client, c, turn):
        start = len(requests)
        response = await client.post("/chat", json={"session_id": turn, "message": query, "platform": "telegram"})
        response.raise_for_status()
        reply = response.json()["response"]
        sent = requests[start:]
        assert reply == "I checked the garden notes."
        prompts = [str(p["system"]) for p in sent if "Member test identity" in str(p["system"])]
        assert prompts and all((approved in p) == (turn in ("first", "next")) for p in prompts)
        results = [
            block
            for p in sent
            for msg in p["messages"]
            for block in msg["content"]
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        assert results and all(not result.get("is_error") for result in results)
        assert all(m not in str((requests, results, response.json())) for m in markers)
        if turn == "next":
            assert "Garden lantern note" in str(results)
        assert not (Path(member.workspace_dir) / filename).exists()
        assert not c["dispatcher"].is_registered("read_file")

    c = await main.create_components(owner)
    try:
        db = c["database"]
        await sharing.change(db, owner, name=secrets.token_hex(4))
        nonce = secrets.token_hex(16)
        async with db.session() as session, session.begin():
            row = await session.get(MemberSharing, owner.agent_id)
            row.pending = {nonce: dict(text=approved, proof="companion", session="room")}
        await sharing.choose(db, owner, nonce, "yes", proof="companion", session="room", summary=approved)
        [item] = (await sharing.overview(db, owner))["items"]
        heart = c["heart"]
        saved = await heart.learn(
            FactInput(
                content=f"The garden lantern uses the indoor switch {fact}.",
                subject="garden lantern",
                category="technical",
                source="user_direct",
            )
        )
        chosen = await c["brain"].record(
            RecordInput(
                description=f"Use the garden lantern {decision}.",
                category="process",
                stakes="low",
                confidence=0.9,
                reasons=[ReasonInput(type="analysis", text="Easy to use.")],
            )
        )
        for i in range(2):
            note = await heart.start_episode(EpisodeInput(summary=f"Garden lantern meeting {i} {episode}"), dedup=False)
            await heart.end_episode(note.id, "success")
        path = Path(owner.workspace_dir) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
        assert fact in (await heart.get_fact(saved.id)).content
        assert decision in (await c["brain"].get(chosen.id)).description
        assert episode in (await heart.get_episode(note.id)).summary
        read, failed = await c["dispatcher"].dispatch("read_file", {"path": filename})
        assert not failed and contents in read
        await sleep(c)
    finally:
        await main.shutdown_components(c)

    requests.clear()
    proof = secrets.token_hex(32)
    member.member_chat_secret_sha256 = hashlib.sha256(proof.encode()).hexdigest()
    app = main.build_app(member)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"X-Nous-Member-Chat": proof}
        ) as client,
    ):
        c = app.state.components
        await chat(client, c, "first")
        for i in range(2):
            note = await c["heart"].start_episode(EpisodeInput(summary=f"Garden lantern note {i}"), dedup=False)
            await c["heart"].end_episode(note.id, "success")
        await sleep(c)
        await chat(client, c, "next")
        db = Database(owner)
        try:
            await sharing.change(db, owner, withdraw=item["id"])
        finally:
            await db.disconnect()
        await chat(client, c, "withdrawn")
        (folder / "items.json").write_text("{")
        await chat(client, c, "broken")


def test_member_network(tmp_path, empty_cluster):
    postgres = empty_cluster[0]
    project = "member-" + secrets.token_hex(6)
    owner_net, db_net, owner = project + "-owner", project + "-db", project + "-peer"
    env = {**os.environ, "MEMBER_IMAGE": IMAGE, "MEMBER_DB_NETWORK": db_net}
    volume = env["MEMBER_SHARE_VOLUME"] = project + "-sharing"
    for key in (
        "CHAT_ID",
        "DB_PASSWORD",
        "CHAT_DIGEST",
        "BOT_TOKEN",
        "MODEL_KEY",
        "EMBEDDING_KEY",
        "SEARCH_KEY",
        "MODEL",
        "BACKGROUND_MODEL",
        "CHAT_PROOF",
    ):
        env["MEMBER_" + key] = secrets.token_hex(24)
    # Replace only the entry point and health check. Use the locally cached PG image as a network probe.
    probe = tmp_path / "probe.yml"
    probe.write_text(
        'services:\n  member-api:\n    entrypoint: ["sleep", "infinity"]\n    healthcheck: {disable: true}\n'
    )
    compose = [
        "docker",
        "compose",
        "-p",
        project,
        "--env-file",
        "/dev/null",
        "--profile",
        "member",
        "-f",
        "docker-compose.member.yml",
        "-f",
        str(probe),
    ]

    def run(*args):
        return subprocess.check_output(args, text=True, env=env).strip()

    for command_user in ("", "nous-shell"):
        env["NOUS_COMMAND_USER"] = command_user
        config = json.loads(run("docker", "compose", "--env-file", "/dev/null", "-f", "docker-compose.yml",
                                "-p", project, "config", "--format", "json"))
        [mount] = [m for m in config["services"]["nous"]["volumes"] if m["target"] == "/var/lib/nous/sharing"]
        assert mount.get("source") == ("member-shares" if command_user else None)
        assert not mount.get("read_only")
    rendered = json.loads(run(*compose, "config", "--format", "json"))["services"]
    assert set(rendered) == {"member-api", "member-telegram"}
    assert set(rendered["member-telegram"]["networks"]) == {"member-chat"}
    for service in rendered.values():
        assert not any(service.get(k) for k in ("ports", "devices", "secrets", "privileged", "cap_add"))
        assert not any("OWNER" in k for k in service["environment"])
    assert "DB_PASSWORD" not in rendered["member-telegram"]["environment"]
    assert "NOUS_MEMBER_CHAT_SECRET" not in rendered["member-api"]["environment"]

    with ExitStack() as stack:
        for net in (owner_net, db_net):
            run("docker", "network", "create", net)
            stack.callback(run, "docker", "network", "rm", net)
            run("docker", "network", "connect", "--alias", "member-postgres", net, postgres)
            stack.callback(run, "docker", "network", "disconnect", net, postgres)
        run("docker", "volume", "create", volume)
        stack.callback(run, "docker", "volume", "rm", volume)
        run("docker", "run", "-d", "--network", owner_net, "--name", owner,
            "-v", volume + ":/var/lib/nous/sharing", IMAGE, "sleep", "infinity")
        stack.callback(run, "docker", "rm", "-fv", owner)
        stack.callback(run, *compose, "down", "-v")
        run(*compose, "up", "-d", "--no-deps", "member-api")
        api = run(*compose, "ps", "-q", "member-api")
        mounts = json.loads(run("docker", "inspect", "--format", "{{json .Mounts}}", api))
        # The probe image itself declares an anonymous PG data directory.
        assert {m["Name"] for m in mounts if m["Destination"] != "/var/lib/postgresql/data"} == {
            project + "_member-workspace",
            project + "_member-chat-files",
            volume,
        }
        assert not next(m["RW"] for m in mounts if m["Name"] == volume)
        assert not rendered["member-telegram"].get("volumes")
        folder = "/var/lib/nous/sharing"
        run("docker", "exec", owner, "chmod", "0700", folder)
        run("docker", "exec", owner, "touch", folder + "/items.json")
        for user in ("1000:1000", "1010:1000"):
            run("docker", "exec", "-u", user, owner, "sh", "-ec",
                f"! touch {folder}/other && ! echo fail > {folder}/items.json && ! cat {folder}/items.json")
        run("docker", "exec", api, "sh", "-ec", f"cat {folder}/items.json && ! touch {folder}/other")
        assert run("docker", "exec", postgres, "getent", "hosts", owner)
        assert run("docker", "exec", api, "getent", "hosts", "member-postgres")
        assert subprocess.run(["docker", "exec", api, "getent", "hosts", owner]).returncode == 2
