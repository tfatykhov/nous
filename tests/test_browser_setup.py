"""First-boot and proxy isolation using an invented database and server."""

import asyncio
import hashlib
import os
from pathlib import Path
from unittest.mock import AsyncMock

import asyncpg
import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from test_model_providers import fresh_database  # noqa: F401

from nous.api import browser_setup as setup
from nous.api.owner_guard import OwnerGuard
from nous.config import Settings
from nous.llm import openai_compat
from nous.owner_login import OwnerFiles
from nous.storage.database import Database
from nous.storage.migrator import run_migrations

BASE = "https://desk.example"
ROOT = Path(__file__).parents[1] / "sql"


@pytest.fixture
def files(tmp_path):
    folder = tmp_path / "owner"
    folder.mkdir(mode=0o700)
    return OwnerFiles(folder)


def settings(**kw):
    return Settings(_env_file=None, ANTHROPIC_API_KEY="", ANTHROPIC_AUTH_TOKEN="", OPENAI_API_KEY="", **kw)


def ordinary(s):
    async def check(request):
        return JSONResponse({"caller": guard.proof(request)})

    guard = OwnerGuard(s)
    return Starlette(routes=[guard.route("/private", check, methods=["GET", "POST"])])


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE, headers={"Origin": BASE})


def test_session_rotation_permissions_and_recovery(files, monkeypatch):
    password, cookie = files.claim("first")
    assert password not in files.login.read_text() and cookie not in files.login.read_text()
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in (files.key, files.login))
    assert not files.authorized("other", cookie)
    assert files.authorized("first", cookie)
    assert files.sign_in("first", "no") is None
    second = files.sign_in("first", password)
    assert second and not files.authorized("first", cookie)
    key = files.key.read_bytes()
    monkeypatch.setattr(os, "geteuid", lambda: 1010)
    with pytest.raises(PermissionError):
        files.reset()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(files, "check", lambda: None)
    # Use the actual privilege check in the container. Simulate a root-owned volume here.
    from types import SimpleNamespace

    original = Path.lstat

    def stat(path):
        if path in (files.login, files.key):
            return SimpleNamespace(st_mode=original(path).st_mode, st_uid=0)
        return original(path)

    monkeypatch.setattr(Path, "lstat", stat)
    replacement = files.reset()
    assert files.key.read_bytes() == key and not files.authorized("first", second)
    assert files.sign_in("first", password) is None
    assert files.sign_in("first", replacement)


async def test_proxy_cannot_take_browser_proof():
    s = settings(mcp_client_ui_secret_sha256=hashlib.sha256(b"fake").hexdigest())
    s._browser_owner = True
    guard = OwnerGuard(s)
    scope = {"type": "http", "headers": [], "nous.browser_owner": True}
    assert not guard.proof(Request(scope))
    scope["headers"] = [(b"x-nous-proxy-secret", b"fake")]
    assert guard.proof(Request(scope)) == "proxy"


@pytest.fixture
async def install(fresh_database, monkeypatch):  # noqa: F811 - shared PostgreSQL fixture
    monkeypatch.setenv("DB_NAME", fresh_database)
    for name in (
        "NOUS_MODEL_SERVER_URL",
        "NOUS_MODEL_SERVER_KEY",
        "NOUS_EMBEDDING_SERVER_URL",
        "NOUS_EMBEDDING_SERVER_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    s = settings()
    conn = await asyncpg.connect(
        user=s.db_user, password=s.db_password, database=s.db_name, host=s.db_host, port=s.db_port
    )
    try:
        yield s, conn
    finally:
        await conn.close()


async def initialize(conn):
    for name in ("migrations/010_subtasks.sql", "migrations/172_browser_setup.sql", "first_boot.sql"):
        await conn.execute((ROOT / name).read_text())


@pytest.mark.postgres_only
async def test_old_empty_database_or_failed_check_starts_as_usual(install, files):
    s, conn = install
    assert not await setup.inspect_install(s, files)
    async with Database(s) as db:
        await run_migrations(db.engine)
    assert not await setup.inspect_install(s, files)
    assert not await conn.fetchval("SELECT count(*) FROM nous_system.browser_setup")
    await conn.execute((ROOT / "first_boot.sql").read_text())
    async with conn.transaction():
        await conn.execute("SELECT * FROM nous_system.browser_setup FOR UPDATE")
        assert not await asyncio.wait_for(setup.inspect_install(s, files), 1)
        # Once a browser owner exists, a failed check must not start Nous without their sign-in.
        files.claim("claimed earlier")
        with pytest.raises(SystemExit):
            await asyncio.wait_for(setup.inspect_install(s, files), 1)
    assert not await setup.inspect_install(s, files)


@pytest.mark.postgres_only
@pytest.mark.parametrize("existing", ["proxy", "owner", "memory", "decision", "model", "volume"])
async def test_use_permanently_closes_enrollment(install, files, existing):
    s, conn = install
    await initialize(conn)
    assert await setup.inspect_install(s, files)
    if existing == "owner":
        s.owner_route_secret_sha256 = "a" * 64
    elif existing == "proxy":
        s.mcp_client_ui_secret_sha256 = "b" * 64
    elif existing == "model":
        s.anthropic_api_key = "invented"
    elif existing == "volume":
        files.key.touch()
    elif existing == "memory":
        await conn.execute("INSERT INTO heart.facts(agent_id,content) VALUES('nous-default','blue')")
    else:
        await conn.execute("""INSERT INTO brain.decisions(agent_id,description,confidence,category,stakes)
                           VALUES('nous-default','blue',.5,'process','low')""")
    assert not await setup.inspect_install(s, files)
    assert await conn.fetchval("SELECT phase FROM nous_system.browser_setup") == "external"
    files.key.unlink(missing_ok=True)
    assert not await setup.inspect_install(settings(), files)


@pytest.mark.postgres_only
async def test_enrollment_login_and_start(install, files, monkeypatch, capsys):
    s, conn = install
    await initialize(conn)
    ident, phase = await setup.inspect_install(s, files)
    s._browser_owner = True
    s.mcp_client_key_file = str(files.key)
    app = setup.BrowserSetup(s, files, ident, phase, ordinary)
    async with app.lifespan(app.shell), client(app) as c:
        code = capsys.readouterr().out.split()[-1]
        assert code not in (await c.get("/health")).text
        assert not (await c.get("/health")).json()["ready"]
        for path in ("/private", "/mcp", "/settings/models", "/owner/finish", "/chat"):
            assert (await c.post(path, json={})).status_code == 403
        data = {"secret": code}
        for origin in ("null", "https://other.example"):
            assert (await c.post("/owner/login", json=data, headers={"Origin": origin})).status_code == 403
        assert (await c.post("/owner/login", data=data)).status_code == 415
        # As a proxy that ends HTTPS passes it on: plain HTTP, the browser's HTTPS origin.
        response = await c.post("http://desk.example/owner/login", json=data)
        assert response.status_code == 200
        cookie = response.headers["set-cookie"].lower()
        assert all(word in cookie for word in ("httponly", "secure", "samesite=strict"))
        password = response.json()["password"]
        assert not app.code
        assert (await c.post("/owner/login", json=data)).status_code == 403
        assert (await c.post("/owner/finish", json={})).status_code == 409
        assert (await c.get("/private")).status_code == 404
        assert (await c.get("/settings/models")).json()["canStoreKeys"]
        await c.post("/owner/logout", json={})
        assert (await c.get("/settings/models")).status_code == 403

    assert await setup.inspect_install(s, files) == (ident, "claimed")
    app = setup.BrowserSetup(s, files, ident, "claimed", ordinary)
    async with app.lifespan(app.shell), client(app) as c:
        assert not app.code
        assert (await c.post("/owner/login", json={"secret": password})).status_code == 200
        monkeypatch.setattr(
            openai_compat, "probe", AsyncMock(return_value={"seconds": 0.2, "tools": True, "schema": True})
        )
        profile = dict(
            servers=[dict(name="desk", address="http://10.1.2.3/v1")],
            models=[dict(server="desk", name="tiny")],
            default="desk/tiny",
        )
        res = await c.put("/settings/models", json={"profile": profile, "revision": 0, "keys": {"desk": "invented"}})
        assert res.status_code == 200
        assert "invented" not in res.text
        assert (await c.post("/owner/finish", json={})).status_code == 200
        assert (await c.get("/private")).json()["caller"] == "proxy"
        assert (await c.post("/private", json={}, headers={"Origin": "http://bad"})).status_code == 403
        assert (await c.post("/owner/logout", json={})).status_code == 200
        assert (await c.get("/private")).status_code == 403
    # A Telegram secret added later leaves the existing dashboard installation in place.
    s.owner_route_secret_sha256 = hashlib.sha256(b"telegram").hexdigest()
    assert await setup.inspect_install(s, files) == (ident, "ready")
    files.key.unlink()
    assert await setup.inspect_install(s, files) == (ident, "unavailable")
    assert password not in capsys.readouterr().out


@pytest.mark.postgres_only
async def test_codes_rotate_restart_and_cannot_be_replayed(install, files, capsys, monkeypatch):
    s, conn = install
    await initialize(conn)
    ident, phase = await setup.inspect_install(s, files)
    s._browser_owner = True
    s.mcp_client_key_file = str(files.key)
    assets = files.root.parent / "dashboard"
    assets.mkdir()
    (assets / "index.html").write_text('<div id="app"></div>')
    monkeypatch.setattr(setup, "DASHBOARD", assets)
    old = setup.BrowserSetup(s, files, ident, phase, ordinary)
    async with old.lifespan(old.shell):
        first = capsys.readouterr().out.split()[-1]
    app = setup.BrowserSetup(s, files, ident, phase, ordinary)
    async with app.lifespan(app.shell), client(app) as c:
        second = capsys.readouterr().out.split()[-1]
        assert 'data-owner="new"' in (await c.get("/dashboard/v2/")).text
        assert first != second
        assert (await c.get("/dashboard/v2/no-such-file.js")).status_code == 404
        assert {
            (method, route.path)
            for route in app.shell.routes
            if route.path.startswith("/owner/")
            for method in route.methods
        } == {("POST", "/owner/" + action) for action in ("login", "logout", "finish")}
        sleep = asyncio.sleep

        async def delay(seconds):
            if seconds == 0.5:
                assert not app.lock.locked()
                return
            await sleep(seconds)

        monkeypatch.setattr(setup.asyncio, "sleep", delay)
        for _ in range(5):
            r = await c.post("/owner/login", json={"secret": first})
            assert r.status_code == 403 and first not in r.text and second not in r.text
        assert app.code == setup.digest(second) and not capsys.readouterr().out
        app.deadline = 0
        assert (await c.post("/owner/login", json={"secret": second})).status_code == 403
        final = capsys.readouterr().out.split()[-1]
        assert final != second
        results = await asyncio.gather(*(c.post("/owner/login", json={"secret": final}) for _ in range(2)))
        assert sorted(r.status_code for r in results) == [200, 403]
        assert sum(bool(r.json().get("password")) for r in results) == 1
        assert all(final not in r.text and r.headers["cache-control"] == "no-store" for r in results)
        assert not app.code


@pytest.mark.postgres_only
async def test_changed_database_between_start_and_claim_blocks_enrollment(install, files, capsys):
    s, conn = install
    await initialize(conn)
    ident, phase = await setup.inspect_install(s, files)
    app = setup.BrowserSetup(s, files, ident, phase, ordinary)
    async with app.lifespan(app.shell), client(app) as c:
        code = capsys.readouterr().out.split()[-1]
        await conn.execute("UPDATE nous_system.agents SET name='used' WHERE id='nous-default'")
        r = await c.post("/owner/login", json={"secret": code})
        assert r.status_code == 409
        assert not files.login.exists() and not files.key.exists()
    assert await setup.inspect_install(s, files) is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("kind", ["no-marker", "owner", "proxy", "busy"])
async def test_normal_entry_and_proxy_unchanged_without_saved_models(install, files, monkeypatch, kind):
    s, conn = install
    monkeypatch.setenv(setup.DIRECTORY, str(files.root))
    if kind != "no-marker":
        await initialize(conn)
    supplied = hashlib.sha256(b"example").hexdigest()
    if kind == "owner":
        s.owner_route_secret_sha256 = supplied
    else:
        s.mcp_client_ui_secret_sha256 = supplied
    async with conn.transaction():
        if kind == "busy":
            await conn.execute("SELECT * FROM nous_system.browser_setup FOR UPDATE")
        app = await asyncio.to_thread(setup.application, s, ordinary)
    assert isinstance(app, Starlette)
    assert not s._browser_owner
    async with client(app) as c:
        c.cookies.set(setup.COOKIE, "irrelevant")
        assert (await c.get("/private")).status_code == 403
        assert (await c.post("/owner/login", json={"secret": "example"})).status_code == 404
        name = "X-Nous-Owner-Secret" if kind == "owner" else "X-Nous-Proxy-Secret"
        assert (await c.post("/private", headers={name: "example"}, json={})).status_code == 200
    assert not any(files.root.iterdir())


async def test_dashboard_distinguishes_paused_heartbeat_from_an_unavailable_runner():
    from nous.api.rest import create_app

    s = settings(heartbeat_enabled=False)
    app = create_app(None, None, None, None, None, s)
    async with client(app) as c:
        assert (await c.get("/heartbeat/findings")).status_code == 503
        s._browser_owner = True
        assert (await c.get("/heartbeat/findings")).json() == {"findings": [], "stats": {}, "paused": True}


@pytest.mark.postgres_only
async def test_missing_browser_volume_starts_normal_app_with_no_enrollment(install, files, monkeypatch):
    s, conn = install
    await initialize(conn)
    await conn.execute("UPDATE nous_system.browser_setup SET phase='ready', seed=NULL")
    monkeypatch.setenv(setup.DIRECTORY, str(files.root))
    monkeypatch.setenv("NOUS_COMMAND_USER", "")
    monkeypatch.setattr(setup, "command_start", lambda env: {})
    app = await asyncio.to_thread(setup.application, s, ordinary)
    assert isinstance(app, Starlette)
    assert not s._browser_owner and s.owner_entry_mode == "enforce" and not s.mcp_enabled
    assert os.environ["NOUS_COMMAND_USER"] == "nous-shell"
    async with client(app) as c:
        assert (await c.post("/owner/login", json={})).status_code == 404
        assert (await c.get("/private")).status_code == 403


@pytest.mark.postgres_only
async def test_browser_install_service_proofs_are_separate(db, files):
    from types import SimpleNamespace

    from starlette.routing import Mount, Route

    from nous.api.rest import create_app

    s = settings(
        owner_entry_mode="enforce",
        owner_route_secret_sha256=setup.digest("telegram"),
        mcp_server_secret_sha256=setup.digest("mcp"),
        mcp_enabled=True,
        a2ui_enabled=True,
        companion_chat_enabled=True,
        companion_proof_required=False,
    )
    s._browser_owner = True
    _, session = files.claim("test")
    app = setup.BrowserSetup(s, files, "test", "ready", ordinary)
    stub = SimpleNamespace()
    app.real = create_app(stub, stub, SimpleNamespace(schedules=None), stub, db, s)

    async def ok(request):
        return JSONResponse({"ok": True})

    async def mcp(scope, receive, send):
        await JSONResponse({"ok": True})(scope, receive, send)

    app.real.routes.append(Mount("/mcp", app=app.real.state.entry_gate.asgi(mcp, name="/mcp")))
    app.real.routes.append(Route("/conversation/unguarded", ok))
    app.real.routes.append(Route("/a2ui/unguarded", ok))
    telegram = {"X-Nous-Owner-Secret": "telegram"}
    async with (
        client(app) as owner,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as service,
    ):
        owner.cookies.set(setup.COOKIE, session)
        assert (await owner.post("/mcp/", json={})).status_code == 403
        assert (await service.post("/mcp/", json={}, headers=telegram)).status_code == 403
        for header in ({"Authorization": "Bearer mcp"}, {"X-Nous-Mcp-Secret": "mcp"}):
            assert (await service.post("/mcp/", json={}, headers=header)).status_code == 200
            assert (await service.get("/conversation/messages", headers=header)).status_code == 403
        assert (
            await service.post("/chat", json={}, headers=telegram)
        ).status_code == 400  # reached chat, missing message
        assert (await service.post("/chat", json={}, headers={"X-Nous-Owner-Secret": "bad"})).status_code == 403
        public = await service.get("/connect")
        assert public.status_code == 200 and "Open in the Nous app" in public.text
        assert public.headers["referrer-policy"] == "no-referrer"
        assert public.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in public.headers["content-security-policy"]
        assert (await service.get("/a2ui/push/config")).status_code == 200
        assert (await service.get("/a2ui/push/installations")).status_code == 403
        opened = await owner.post("/a2ui/devices/pairings", json={"person": "Garden", "name": "Tablet"})
        assert opened.status_code == 200
        redeemed = await service.post(
            "/a2ui/devices/redeem", json={"code": opened.json()["code"], "installation_id": "test-home"}
        )
        assert redeemed.status_code == 200
        device = redeemed.json()
        assert device["person"] == "Garden" and device["name"] == "Tablet"
        phone = {"X-Nous-Device-Token": device["token"]}
        try:
            assert (await service.get("/conversation/messages", headers=phone)).status_code == 403
            assert (
                await owner.put("/a2ui/devices/" + device["device_id"] + "/chat", json={"allowed": True})
            ).status_code == 200
            assert (await service.get("/conversation/messages", headers=phone)).status_code == 200
            for path in ("/conversation/unguarded", "/a2ui/unguarded", "/settings/models", "/a2ui/devices"):
                assert (await service.get(path, headers=phone)).status_code == 403
            assert (await service.post("/chat", json={}, headers=phone)).status_code == 403
            assert (await service.get("/a2ui/surfaces", headers={"X-Nous-Device-Token": "bad"})).status_code == 403
        finally:
            assert (await service.post("/a2ui/devices/unpair", headers=phone)).status_code == 200
        assert (await service.get("/conversation/messages", headers=phone)).status_code == 403


@pytest.mark.postgres_only
@pytest.mark.parametrize("source", ["chat", "Conversation", "default"])
async def test_chatgpt_only_setup_needs_a_real_test_before_starting(install, files, monkeypatch, capsys, source):
    from nous.llm import plan_inference, plan_session
    from tests.test_model_tools import sse
    from tests.test_plan_session import Issuer, manage

    s, conn = install
    await initialize(conn)
    monkeypatch.setenv(plan_session.DIRECTORY, str(files.root))
    monkeypatch.delenv("NOUS_COMMAND_USER", raising=False)
    ident, phase = await setup.inspect_install(s, files)
    s._browser_owner = True
    s.mcp_client_key_file = str(files.key)
    fake = Issuer()
    monkeypatch.setattr(plan_session, "public_service_client", fake.connect)
    ok = False

    def complete(req):
        assert req.url.path == "/v1/responses"
        assert b"Reply OK." in req.content
        if not ok:
            return httpx.Response(503)
        message = dict(type="message", content=[dict(type="output_text", text="OK")])
        return sse(dict(type="response.completed", response=dict(status="completed", output=[message])))

    monkeypatch.setattr(
        plan_inference, "guarded_client", lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(complete))
    )
    app = setup.BrowserSetup(s, files, ident, phase, ordinary)
    async with app.lifespan(app.shell), client(app) as c:
        code = capsys.readouterr().out.split()[-1]
        assert (await c.post("/owner/login", json={"secret": code})).status_code == 200
        assert (await c.get("/settings/models/chatgpt/helper.py")).status_code == 200
        await fake.register()
        await manage("models")
        target = "ChatGPT/zeta"
        profile = {"default": target} if source == "default" else {"choices": {source: {"model": target}}}
        result = await c.put("/settings/models", json={"profile": profile, "revision": 0})
        assert result.status_code == 200
        assert bool(result.json()["profile"]["default"]) == (source == "default")
        assert (await c.post("/owner/finish", json={})).status_code == 409
        ok = True
        assert (await c.post("/owner/finish", json={})).status_code == 200
        assert (await c.get("/private")).json()["caller"] == "proxy"
        assert plan_session.summary()["accounts"][0]["grants"] == []
