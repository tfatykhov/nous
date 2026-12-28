"""First-boot Compose enrollment. Existing installations use the ordinary app."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import time
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path

from sqlalchemy import text
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Match, Route
from starlette.staticfiles import StaticFiles

from nous.api.model_routes import model_routes
from nous.api.owner_guard import DEVICE_TOKEN_HEADER, OwnerGuard
from nous.brain.rebuild import Rebuild
from nous.llm.directory import Directory
from nous.owner_login import DIRECTORY, OwnerFiles, digest
from nous.storage.database import Database
from nous.storage.migrator import run_migrations
from nous.utils import command_start

log = logging.getLogger(__name__)
DASHBOARD = Path(__file__).resolve().parents[2] / "static/dashboard-v2/dist"
COOKIE = "nous_owner"
NO_CACHE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"}
LOCK = text("SELECT installation::text, phase FROM nous_system.browser_setup FOR UPDATE NOWAIT")


async def unused(conn):
    # The Compose snapshot covers edits to the seeded rows, not just new rows.
    same_seed = await conn.scalar(
        text("""
        SELECT seed = jsonb_build_array(
            (SELECT jsonb_agg(a ORDER BY id) FROM nous_system.agents a),
            (SELECT jsonb_agg(f ORDER BY id) FROM nous_system.frames f),
            (SELECT jsonb_agg(g ORDER BY id) FROM brain.guardrails g))
        FROM nous_system.browser_setup
    """)
    )
    if not same_seed:
        return False
    # Include all agents and any new tables. Identifiers are quoted by PostgreSQL.
    tables = await conn.scalars(
        text("""
        SELECT format('%I.%I', schemaname, tablename) FROM pg_tables
        WHERE schemaname IN ('brain','heart','nous_system','scoring')
          AND (schemaname, tablename) NOT IN (
            ('nous_system','agents'), ('nous_system','frames'),
            ('brain','guardrails'), ('nous_system','browser_setup'))
    """)
    )
    for table in tables:
        if (await conn.exec_driver_sql(f"SELECT 1 FROM {table} LIMIT 1")).first():
            return False
    return True


async def inspect_install(settings, files):
    """Only a positive match can open enrollment. Never hold up ordinary startup."""
    db = Database(settings)
    try:
        async with asyncio.timeout(2), db.engine.begin() as conn:
            await conn.execute(text("SET LOCAL lock_timeout = '100ms'"))
            if not await conn.scalar(text("SELECT to_regclass('nous_system.browser_setup')")):
                return None
            row = (await conn.execute(LOCK)).first()
            if not row or row.phase == "external":
                return None
            # A proxy takes over the dashboard. After enrollment Telegram can have an
            # independent owner secret without changing the dashboard sign-in.
            external = settings.mcp_client_ui_secret_sha256 or (
                row.phase != "ready" and settings.owner_route_secret_sha256
            )
            if row.phase == "new":
                external = external or any(
                    (
                        settings.anthropic_api_key,
                        settings.anthropic_auth_token,
                        settings.openai_api_key,
                        settings.mcp_client_key_file,
                        settings.mcp_server_secret_sha256,
                        os.getenv("NOUS_MODEL_SERVER_URL"),
                        os.getenv("NOUS_MODEL_SERVER_KEY"),
                        os.getenv("NOUS_EMBEDDING_SERVER_URL"),
                        os.getenv("NOUS_EMBEDDING_SERVER_KEY"),
                    )
                )
                if not external:
                    files.check()
                    external = any(files.root.iterdir()) or not await unused(conn)
            elif not external:
                # This database already belongs to a browser owner. File loss
                # is distinct from an external install and never reopens setup.
                try:
                    matches = files.read()["installation"] == row.installation
                except (OSError, ValueError, KeyError, TypeError):
                    matches = False
                if not matches:
                    return row.installation, "unavailable"
            if external:
                await conn.execute(text("UPDATE nous_system.browser_setup SET phase='external', seed=NULL"))
                return None
            return row.installation, row.phase
    except Exception:
        if files.login.exists():
            # A browser owner exists. The ordinary app would open their routes without a sign-in.
            raise SystemExit("Cannot check the browser owner. Start again when the database answers.") from None
        log.info("Browser enrollment unavailable. Continuing normal startup.")
        return None
    finally:
        await db.disconnect()


def application(settings, build_app):
    if not os.getenv(DIRECTORY):
        return build_app(settings)
    files = OwnerFiles(Path(os.environ[DIRECTORY]))
    # Restoring an owner volume or moving behind a proxy must not restore
    # root shell access while the owner's plan credentials are still there.
    if (files.root / "chatgpt").exists() or files.login.exists():
        if not os.environ.get("NOUS_COMMAND_USER", "").strip():
            os.environ["NOUS_COMMAND_USER"] = "nous-shell"
        command_start({})
    found = asyncio.run(inspect_install(settings, files))
    if not found:
        return build_app(settings)
    os.environ["NOUS_COMMAND_USER"] = "nous-shell"
    command_start({})  # Fail closed before starting jobs if the image lacks user separation.
    settings.owner_entry_mode = "enforce"
    settings.mcp_enabled = bool(settings.mcp_server_secret_sha256)
    if found[1] == "unavailable":
        # Keep workers running with no enrollment, cookie proof or unguarded chat.
        log.error("Restore the original owner volume for this browser installation.")
        return build_app(settings)
    settings._browser_owner = True
    settings.mcp_client_key_file = str(files.key)
    return BrowserSetup(settings, files, *found, build_app)


def answer(status=200, **body):
    return JSONResponse(body, status_code=status, headers=NO_CACHE)


class BrowserSetup:
    def __init__(self, settings, files, installation, phase, build_app):
        self.settings, self.files, self.installation = settings, files, installation
        self.phase, self.build_app = phase, build_app
        self.real = None
        self.lock = asyncio.Lock()
        self.code = None
        self.deadline = 0
        self.guard = OwnerGuard(settings)
        self.assets = StaticFiles(directory=DASHBOARD, check_dir=False)
        self.shell = Starlette(
            lifespan=self.lifespan,
            routes=[
                Route("/owner/login", self.login, methods=["POST"]),
                Route("/owner/logout", self.logout, methods=["POST"]),
                Route("/owner/finish", self.finish, methods=["POST"]),
                *model_routes(settings, self.guard),
            ],
        )

    def rotate(self):
        raw = secrets.token_urlsafe(24)
        self.code = digest(raw)
        self.deadline = time.monotonic() + 3600
        # Container stdout only. Never use the application log or a response.
        print("Nous one-time setup code:", raw, flush=True)

    async def renew(self):
        while self.phase == "new":
            await asyncio.sleep(max(0, self.deadline - time.monotonic()))
            async with self.lock:
                if self.phase == "new" and time.monotonic() >= self.deadline:
                    self.rotate()

    @asynccontextmanager
    async def lifespan(self, app):
        task = None
        async with AsyncExitStack() as self.stack:
            if self.phase == "ready":
                await self.start()
            else:
                self.db = Database(self.settings)
                self.stack.push_async_callback(self.db.disconnect)
                if self.phase == "claimed":
                    await self.models()
                else:
                    self.rotate()
                    task = asyncio.create_task(self.renew())
            try:
                yield
            finally:
                if task is not None:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    async def models(self):
        await run_migrations(self.db.engine)
        # Keep the normal settings pristine until the actual app starts.
        local = self.settings.model_copy()
        directory = Directory(local, self.db)
        await directory.load(seed_environment=False)
        self.search = Rebuild(directory)
        await self.search.load()
        self.settings._model_providers = directory
        self.stack.push_async_callback(self.search.close)
        self.stack.push_async_callback(self.search.live.close)

    async def start(self):
        app = self.build_app(self.settings)
        await self.stack.enter_async_context(app.router.lifespan_context(app))
        self.real = app

    async def claim(self):
        async with self.db.engine.begin() as conn:
            row = (await conn.execute(LOCK)).one()
            if row.installation != self.installation or row.phase != "new" or not await unused(conn):
                raise PermissionError("Enrollment closed.")
            password, session = self.files.claim(self.installation)
            await conn.execute(text("UPDATE nous_system.browser_setup SET phase='claimed', seed=NULL"))
        self.code = None
        self.phase = "claimed"
        await self.models()
        return password, session

    async def login(self, request):
        data = bytearray()
        async for block in request.stream():
            if len(data) + len(block) > 512:
                return answer(413, error="Sign-in too long.")
            data.extend(block)
        try:
            secret = json.loads(data)["secret"]
            if not isinstance(secret, str) or not secret.isascii():
                raise ValueError()
        except (ValueError, KeyError, TypeError, RecursionError):
            return answer(400, error="Enter the code or password.")
        async with self.lock:
            password = session = None
            if self.phase == "new":
                if time.monotonic() >= self.deadline:
                    self.rotate()
                if self.code and hmac.compare_digest(self.code, digest(secret)):
                    try:
                        password, session = await self.claim()
                    except (OSError, ValueError):
                        self.code = None
                        return answer(409, error="Setup changed. Restart Nous and check the owner volume.")
            else:
                try:
                    session = self.files.sign_in(self.installation, secret)
                except (OSError, ValueError, KeyError, TypeError):
                    return answer(503, error="Sign-in unavailable. Check the owner volume on the host.")
        if not session:
            await asyncio.sleep(0.5)
            return answer(403, error="Sign-in refused. Check your password or the latest code.")
        result = answer(password=password)
        secure = request.headers.get("origin", "").startswith("https:")
        result.set_cookie(COOKIE, session, httponly=True, secure=secure, samesite="strict")
        return result

    async def logout(self, request):
        self.files.authorized(self.installation, request.cookies.get(COOKIE), logout=True)
        result = answer()
        result.delete_cookie(COOKIE)
        return result

    async def finish(self, request):
        async with self.lock:
            if self.phase != "claimed":
                return answer(409, error="Setup is already complete.")
            if not self.files.authorized(self.installation, request.cookies.get(COOKIE)):
                return answer(403, error="Sign in again.")
            d = self.search.directory
            async with d.lock:
                target = d.profile.default
                chat_model = target or d.selected("chat")
                if chat_model.startswith("ChatGPT/"):
                    from nous.llm.openai_compat import OpenAICompatible, ProviderError
                    from nous.observability.model_calls import CallContext, context_kwargs

                    try:
                        probe = OpenAICompatible(d)
                        await probe.call(
                            {"model": chat_model, "messages": [{"role": "user", "content": "Reply OK."}]},
                            **context_kwargs(probe, CallContext(purpose="chat", plan_origin="chat")),
                        )
                    except ProviderError:
                        return answer(409, error="The ChatGPT test failed. Check the active account and model.")
                elif (
                    not target
                    or not d.profile.available(target, False)
                    or d.probes.get(target, {}).get("seconds") is None
                ):
                    return answer(409, error="Save a default model that passed its test first.")
                async with self.db.engine.begin() as conn:
                    row = (await conn.execute(LOCK)).one()
                    if row.installation != self.installation or row.phase != "claimed":
                        return answer(409, error="Setup changed. Reload the page.")
                    await conn.execute(text("UPDATE nous_system.browser_setup SET phase='ready'"))
                self.phase = "ready"
                await self.search.close()
                await self.search.live.close()
                self.settings._model_providers = None
                await self.start()
            return answer()

    def device_route(self, request):
        """Only the matched handler can grant chat or companion access. No path prefix grants it."""
        for route in self.real.routes:
            if route.matches(request.scope)[0] != Match.FULL:
                continue
            if not isinstance(route, Route):
                return False
            if getattr(route.endpoint, "pairing_guarded", False):
                return True
            return DEVICE_TOKEN_HEADER in request.headers and (
                getattr(route.endpoint, "chat_guarded", False) or getattr(route.endpoint, "companion_proof", False)
            )
        return False

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.shell(scope, receive, send)
        if scope["type"] != "http":
            return await send({"type": "websocket.close", "code": 1008})
        request = Request(scope)
        path = scope["path"]
        read = request.method in {"GET", "HEAD"}

        if path == "/health" and read:
            if self.real:
                return await self.real(scope, receive, send)
            return await answer(status_text="No model chosen yet", ready=False)(scope, receive, send)
        if read and path in ("/", "/dashboard", "/dashboard/", "/dashboard/v2"):
            return await RedirectResponse("/dashboard/v2/")(scope, receive, send)
        if read and path.startswith("/dashboard/v2/") and path not in ("/dashboard/v2/", "/dashboard/v2/index.html"):
            # Only serve the packaged files, never a workspace overlay on the sign-in origin.
            try:
                return await self.assets(dict(scope, path=path.removeprefix("/dashboard/v2")), receive, send)
            except HTTPException as exc:
                return await answer(exc.status_code, error="Dashboard file unavailable.")(scope, receive, send)
        # The peer protocol checks its own proof and must never inherit a browser session.
        if self.real and request.method == "POST" and path == "/peer/v1":
            return await self.real(scope, receive, send)
        # The pairing handoff and public Firebase client configuration carry no owner data.
        if self.real and read and path in ("/connect", "/a2ui/push/config"):
            return await self.real(scope, receive, send)
        # Pin the two public OAuth GETs here. A client route change must not
        # implicitly grant another path an exception to browser sign-in.
        if (
            self.real
            and request.method == "GET"
            and self.settings.mcp_client_enabled
            and path in ("/integrations/mcp/oauth/callback", "/integrations/mcp/oauth/client-metadata.json")
        ):
            return await self.real(scope, receive, send)

        if path == "/mcp" or path.startswith("/mcp/"):
            gate = getattr(self.real.state, "entry_gate", None) if self.real and self.settings.mcp_enabled else None
            if gate and gate.has_mcp_key(request):
                return await self.real(scope, receive, send)
            return await answer(403, error="MCP credentials required.")(scope, receive, send)

        signed = self.phase != "new" and self.files.authorized(self.installation, request.cookies.get(COOKIE))
        if read and path in ("/dashboard/v2/", "/dashboard/v2/index.html"):
            stage = self.phase if signed or self.phase == "new" else "login"
            html = (DASHBOARD / "index.html").read_text()
            html = html.replace('id="app"', f'id="app" data-owner="{stage}"', 1)
            return await HTMLResponse(html, headers=NO_CACHE)(scope, receive, send)

        if self.real and not signed and not path.startswith("/owner/"):
            # Services present their own proof. Never set the browser-owner flag for them.
            if self.guard.proof(request) == "owner" or self.device_route(request):
                return await self.real(scope, receive, send)

        if not read:
            # A proxy that ends HTTPS passes plain HTTP on, so only the host is compared.
            if (
                request.headers.getlist("origin")
                not in ([f"{scheme}://{request.url.netloc}"] for scheme in ("http", "https"))
                or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
            ):
                return await answer(403, error="Open the dashboard on this server.")(scope, receive, send)
            if not OwnerGuard._proxy_media_ok(request):
                return await answer(415, error="Use JSON.")(scope, receive, send)
        if path != "/owner/login" and not signed:
            return await answer(403, error="Owner sign-in required.")(scope, receive, send)
        if signed:
            scope["nous.browser_owner"] = True
        if path.startswith("/owner/"):
            return await self.shell(scope, receive, send)
        if not self.real:
            if self.phase != "claimed":
                return await answer(503, error="Nous is starting. Try again shortly.")(scope, receive, send)
            return await self.shell(scope, receive, send)
        return await self.real(scope, receive, send)
