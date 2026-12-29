"""F130 page publication, storage, approval and companion reads."""

import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from f099_support import OWNER_DIGEST, OWNER_HEADERS
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from test_a2ui_actions import _body
from test_a2ui_rest import MockAgentRunner, brain, cognitive  # noqa: F401

from nous.a2ui import page_checks
from nous.a2ui.actions import ActionRouter
from nous.a2ui.dsl import SurfaceValidationError
from nous.a2ui.page_frame import script_hash
from nous.a2ui.page_publish import Publish, card, prune_reviews, publish, register_page_tool
from nous.a2ui.pages import HELPER, PageContent, PageError, validate_links
from nous.a2ui.service import SurfaceService
from nous.api.execution_context import ExecutionContext
from nous.api.rest import create_app
from nous.api.tool_record import recorded
from nous.api.tools import ToolDispatcher
from nous.autonomy.store import AutonomyStore
from nous.cognitive.ledger_store import detail_input
from nous.heart.censors import CensorManager
from nous.storage.models import A2uiPage, A2uiSurface, Censor

pg = pytest.mark.postgres_only
HTML = "<html><body><p>Example</p><script>nous.ready();</script></body></html>"
ARGS = {
    "file_path": "page.html",
    "title": "Report",
    "summary": "An example",
    "reason": "This draws a map.",
    "dedup_key": "demo",
}


@pytest.mark.parametrize(
    "code",
    [
        '<script src="app.js"></script>',
        '<button onclick="go()">',
        "<script>eval(code)</script>",
        '<script type="text/python">pass</script>',
        '<script type="application/wasm+base64">abc</script>',
        '<script type="application/json">bad</script>',
        '<script type="application/wasm+base64"></script>',
        '<script type="application/json"></script>',
        '<img src="pic.jpg">',
        "<style>body{background:url(pic)}</style>",
        '<link rel=stylesheet href="/sheet">',
        '<style>@import "foo";</style>',
        "</html><html>",
    ],
)
def test_inline_only(code):
    with pytest.raises(PageError):
        page_checks.Document().parse(f"<html>{code}</html>")


def test_page_contract():
    content = PageContent(HTML, 1, [])
    page = card(
        content, dict(title="Card", summary="Short", origin="chat", reason="Map", model={}, links=[], sources=[])
    )
    page.validate()
    for attr, bad in [
        ("kind", "micro_app"),
        ("priority", 2),
        ("allowed_actions", ["app.act"]),
        ("components", page.components * 2),
    ]:
        original = getattr(page, attr)
        setattr(page, attr, bad)
        with pytest.raises(SurfaceValidationError):
            page.validate()
        setattr(page, attr, original)
    good = {"id": "one", "label": "Documentation", "url": "https://example.invalid/"}
    validate_links([good])
    for links in [[good, good], [dict(good, url="http://example.invalid")], [good] * 11]:
        with pytest.raises(PageError):
            validate_links(links)


@pytest.fixture
async def world(settings, db, tmp_path, monkeypatch):
    st = settings.model_copy(
        update=dict(
            agent_id="page-" + uuid.uuid4().hex,
            workspace_dir=str(tmp_path),
            owner_route_secret_sha256=OWNER_DIGEST,
            a2ui_enabled=True,
            a2ui_page_cards_enabled=True,
            telegram_chat_id=None,
            telegram_bot_token=None,
        )
    )
    rules = AsyncMock(return_value=False)
    service = SurfaceService(db, st, heart=SimpleNamespace(censors=SimpleNamespace(page_blocked=rules)))
    trial = AsyncMock()
    monkeypatch.setattr(page_checks, "trial", trial)
    path = tmp_path / "page.html"
    path.write_text(HTML)

    async def send(**opts):
        return await publish(service, Publish(**(ARGS | opts)), origin="chat")

    async def surfaces():
        async with db.session() as s:
            return list(
                await s.scalars(
                    select(A2uiSurface).where(A2uiSurface.agent_id == st.agent_id, A2uiSurface.status == "live")
                )
            )

    async def versions():
        async with db.session() as s:
            return list(
                await s.scalars(select(A2uiPage).where(A2uiPage.agent_id == st.agent_id).order_by(A2uiPage.version))
            )

    yield SimpleNamespace(**locals())
    await service.drain()
    async with db.session() as s:
        await s.execute(delete(A2uiSurface).where(A2uiSurface.agent_id == st.agent_id))
        await s.commit()
    assert not await versions()


@pg
@pytest.mark.parametrize("option", ["open", "card"])
async def test_approval_holds_exact_document(db, world, option):
    w = world
    result = await w.send()
    assert result["status"] == "awaiting_approval"
    (prompt,) = await w.surfaces()
    assert prompt.kind == "approval_gate" and "PageFrame" not in str(prompt.components)
    assert [o["label"] for o in prompt.data_model["options"]] == ["Open page", "Use a card instead"]
    assert prompt.data_model["risk"] == ""
    assert prompt.data_model["summary"] == "An example\n\nWhy a page: This draws a map."
    with pytest.raises(PageError, match="This page is waiting for approval"):
        await w.send()
    assert w.trial.await_count == 1
    w.path.write_text("changed")
    router = ActionRouter(db, w.st, w.service)
    body = _body("approval.choose", prompt.surface_id, nonce=prompt.nonce, context={"optionId": option})
    code, _ = await router.handle(body, content_type="application/json")
    assert code == 403
    code, out = await router.handle(body, content_type="application/json", owner_verified=True)
    assert code == 200, out
    if option == "card":
        assert not await w.surfaces()
        return
    (page,) = await w.surfaces()
    assert page.kind == "page" and page.allowed_actions == ["app.close"]
    assert next(v for v in await w.versions() if v.surface_id == page.surface_id).html == HTML
    w.path.write_text(HTML)
    assert (await w.send(reason=""))["version"] == 2
    assert len(await w.surfaces()) == 1


@pg
async def test_versions_restore_and_cap(world):
    w = world
    w.st.a2ui_page_cards_ask_first = False
    for i in range(1, 4):
        w.path.write_text(HTML.replace("Example", str(i)))
        assert (await w.send())["version"] == i
    assert (await w.send(file_path=None, restore_version=1))["version"] == 4
    rows = await w.versions()
    assert [v.version for v in rows] == [2, 3, 4]
    assert "<p>1</p>" in rows[-1].html and HELPER not in rows[-1].html
    assert rows[-1].script_hashes == [script_hash("nous.ready();")]
    with pytest.raises(PageError):
        await w.send(file_path=None, restore_version=1)
    for n in range(3):
        await w.send(dedup_key=str(n))
    assert len(await w.surfaces()) == 3
    assert all(s.dedup_key != "page:demo" for s in await w.surfaces())


@pg
async def test_dry_run_and_stop_rules(world):
    w = world
    assert (await w.send(dry_run=True))["status"] == "dry_run"
    assert not await w.surfaces() and not await w.versions()
    source, visible = w.rules.await_args.args
    assert "nous.ready()" in source and "nous.ready()" not in visible and "Example" in visible
    for name in ["facts_search", "recent_episodes", "health_series", "money", "agent_script"]:
        with pytest.raises(PageError, match="Memory, health and money"):
            await w.send(data_sources=[{"source": name, "key": "x"}])
    for opts in [dict(reason=""), dict(file_path="../else.html"), dict(restore_version=1)]:
        with pytest.raises(PageError):
            await w.send(**opts)
    w.rules.return_value = True
    with pytest.raises(PageError, match="stop rule"):
        await w.send()
    assert w.trial.await_count == 1
    w.st.a2ui_page_max_bytes = 10
    with pytest.raises(PageError, match="too large"):
        await w.send()
    assert not await w.surfaces()


@pg
async def test_failed_version_writes_nothing(world):
    w = world
    w.st.a2ui_page_cards_ask_first = False
    await w.send()
    w.trial.side_effect = PageError("Not ready")
    with pytest.raises(PageError):
        await w.send()
    assert len(await w.versions()) == 1
    (page,) = await w.surfaces()
    assert page.components[0]["version"] == 1


@pg
async def test_tool_toggle_and_context(world, db):
    w = world
    w.st.a2ui_page_cards_enabled = False
    dispatcher = ToolDispatcher()
    store = AutonomyStore(db, w.st)
    register_page_tool(dispatcher, w.service, store)
    assert not dispatcher.is_registered("publish_page")
    store._set("a2ui_page_cards_enabled", True)
    assert dispatcher.is_registered("publish_page")
    for kind in ("mcp", "background", "interactive"):
        ctx = ExecutionContext(kind=kind, session_id="demo")
        text, error = await dispatcher.dispatch("publish_page", ARGS | {"dry_run": True}, context=ctx)
        assert error == (kind == "mcp"), text
    text, error = await dispatcher.dispatch(
        "publish_page", ARGS, context=ExecutionContext(kind="subtask", outside=True)
    )
    assert error and not await w.surfaces()
    store._set("a2ui_page_cards_enabled", False)
    assert not dispatcher.is_registered("publish_page")
    assert recorded("publish_page", ARGS, "data") == ({}, "")
    assert detail_input("publish_page", ARGS) == "{}"
    await store.close()


@pg
async def test_companion_pages(world, db, brain, heart, cognitive):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    sid = (await w.send())["surface_id"]
    app = create_app(
        MockAgentRunner(),
        brain,
        heart,
        cognitive,
        db,
        w.st,
        surface_service=w.service,
        action_router=ActionRouter(db, w.st, w.service),
    )
    url = f"/a2ui/pages/{sid}/1"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.invalid") as c:
        w.st.companion_proof_required = True
        assert (await c.get(url)).status_code in (401, 403)
        c.headers.update(OWNER_HEADERS)
        assert (await c.get(url)).text == "Open this in Chrome or Edge"
        c.headers.update({"User-Agent": "Chrome/156.0"})
        page = await c.get(url)
        assert page.status_code == 200 and HELPER in page.text
        assert page.headers["connection-allowlist"] == "()"
        assert script_hash(HELPER) in page.headers["content-security-policy"]
        assert page.headers["cache-control"] == "private, no-cache"
        assert (await c.get(url, headers={"if-none-match": page.headers["etag"]})).status_code == 304
        shell = await c.get(url + "/shell")
        assert 'sandbox="allow-scripts"' in shell.text and shell.headers["etag"] != page.headers["etag"]
        assert "http://" not in shell.text and "https://" not in shell.text
        path = quote(url, safe="/")
        assert f'src="{path}"' in shell.text
        policy = shell.headers["content-security-policy"]
        assert f"frame-src example.invalid{path};" in policy and "://" not in policy
        assert (await c.get(url + "0")).status_code == 404
        owner = w.st.agent_id
        w.st.agent_id = "other"
        for path in (url, url + "/shell"):
            assert (await c.get(path)).status_code == 404
        w.st.agent_id = owner
        w.st.a2ui_page_cards_enabled = False
        for path in (url, url + "/shell"):
            assert (await c.get(path)).status_code == 404
        w.st.a2ui_page_cards_enabled = True
        await w.service.close(sid)
        assert (await c.get(url)).status_code == 404


@pg
async def test_page_stop_rules_check_the_whole_file(world, db):
    w = world
    vector = [1.0] + [0.0] * 1535
    embeddings = SimpleNamespace(embed=AsyncMock(return_value=vector))
    manager = CensorManager(db, embeddings, w.st.agent_id)
    async with db.session() as s:
        rule = Censor(agent_id=w.st.agent_id, trigger_pattern="stopword", action="refuse", reason="test")
        s.add(rule)
        await s.commit()
        try:
            assert await manager.page_blocked("x" * 59997 + "STOPWORD", "Only prose")
            embeddings.embed.assert_not_awaited()
            with pytest.raises(RuntimeError):
                await manager.page_blocked("safe", "Only prose")
            rule.embedding = vector
            await s.commit()
            assert await manager.page_blocked("private script", "Only prose")
            embeddings.embed.assert_awaited_once_with("Only prose", fail_fast=True)
            embeddings.embed.return_value = None
            with pytest.raises(RuntimeError):
                await manager.page_blocked("safe", "Only prose")
        finally:
            await s.delete(rule)
            await s.commit()


@pg
async def test_approval_rechecks_current_rules(world, db):
    w = world
    await w.send()
    (prompt,) = await w.surfaces()
    body = _body("approval.choose", prompt.surface_id, nonce=prompt.nonce, context={"optionId": "open"})
    w.rules.return_value = True
    await ActionRouter(db, w.st, w.service).handle(body, content_type="application/json", owner_verified=True)
    assert [s.kind for s in await w.surfaces()] == ["approval_gate"]
    assert w.rules.await_count == 2


@pg
async def test_live_data_refresh_and_close(world, db):
    w = world
    w.st.a2ui_page_cards_ask_first = False
    resolve = AsyncMock(side_effect=[{"count": 1}, {"count": 2}])
    w.service.page_sources = SimpleNamespace(resolve=resolve)
    sid = (await w.send(data_sources=[{"source": "subtasks", "key": "count"}]))["surface_id"]
    (page,) = await w.surfaces()
    router = ActionRouter(db, w.st, w.service)
    assert page.data_model["count"] == 1 and page.data_model["meta"]["live"]
    call = {"surfaceId": sid, "functionCallId": "example", "callFunction": {"call": "app.refine"}}
    body = {"callAgentFunction": call, "metadata": {"extensions": {"com_nous_nonce": page.nonce}}}
    assert (await router.handle_call(body, content_type="application/json"))[0] == 404
    call["callFunction"]["call"] = "app.refresh"
    code, out = await router.handle_call(body, content_type="application/json")
    assert code == 200, out
    (updated,) = await w.surfaces()
    assert updated.data_model["count"] == 2
    close = _body("app.close", sid, nonce=updated.nonce)
    assert (await router.handle(close, content_type="application/json"))[0] == 200
    assert not await w.surfaces()


@pg
async def test_transaction_rolls_back_pointer(world, monkeypatch):
    w = world
    w.st.a2ui_page_cards_ask_first = False
    await w.send()
    monkeypatch.setattr(PageContent, "save", AsyncMock(side_effect=RuntimeError("write failed")))
    with pytest.raises(RuntimeError, match="write failed"):
        await w.send()
    (page,) = await w.surfaces()
    assert page.components[0]["version"] == 1
    assert len(await w.versions()) == 1


@pg
async def test_generated_key_reuses_an_open_page(world):
    w = world
    w.st.a2ui_page_cards_ask_first = False
    result = await w.send(dedup_key=None)
    w.st.a2ui_page_cards_ask_first = True
    updated = await w.send(dedup_key=result["dedup_key"], reason="")
    assert updated["status"] == "published" and updated["version"] == 2
    assert updated["surface_id"] == result["surface_id"]


@pg
async def test_disabled_during_trial_does_not_create_a_card(world):
    w = world

    async def disable(*args):
        w.st.a2ui_page_cards_enabled = False

    w.trial.side_effect = disable
    with pytest.raises(ValueError, match="disabled"):
        await w.send()
    assert not await w.surfaces() and not await w.versions()


def test_keep_only_twenty_finished_reviews(tmp_path):
    for i in range(22):
        folder = tmp_path / f"{i:032x}"
        folder.mkdir()
        marker = folder / ".nous-page-review"
        marker.touch()
        os.utime(marker, (i, i))
        (folder / "390.png").touch()
    other = tmp_path / uuid.uuid4().hex
    other.mkdir()
    (other / "390.png").touch()
    prune_reviews(tmp_path)
    assert (other / "390.png").exists()
    assert sorted(int(p.name, 16) for p in tmp_path.iterdir() if p != other) == list(range(2, 22))


@pg
async def test_browser_through_companion_routes(world, db, brain, heart, cognitive):  # noqa: F811
    playwright = pytest.importorskip("playwright.async_api")
    from nous.browser.session import CHROMIUM_ARGS, _browser_user_launch

    w = world
    w.st.a2ui_page_cards_ask_first = False
    w.st.companion_proof_required = True
    sid = (await w.send())["surface_id"]
    assert sid.startswith("nous:chat:page:")
    path = f"/a2ui/pages/{quote(sid, safe='')}/1"
    app = create_app(
        MockAgentRunner(),
        brain,
        heart,
        cognitive,
        db,
        w.st,
        surface_service=w.service,
        action_router=ActionRouter(db, w.st, w.service),
    )
    # The browser sees HTTPS. The ASGI side of the proxy sees HTTP.
    origin = "https://companion.invalid"
    visited = []
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://companion.invalid") as client:

        async def serve(route):
            url = route.request.url
            if url == origin + "/":
                return await route.fulfill(
                    content_type="text/html",
                    body=f'<script>onmessage=e=>{{if(e.data.type==="ready") window.ready=true}}</script>'
                    f'<iframe src="{path}/shell"></iframe>',
                )
            if url not in (origin + path, origin + path + "/shell"):
                return await route.abort()
            relative = url.removeprefix(origin)
            response = await client.get(relative, headers={**OWNER_HEADERS, "user-agent": "Chrome/156.0"})
            visited.append((relative, response.status_code))
            await route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        async with playwright.async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=CHROMIUM_ARGS, **_browser_user_launch(p))
            try:
                tab = await browser.new_page()
                await tab.route("**/*", serve)
                await tab.goto(origin + "/")
                await tab.wait_for_function("window.ready", timeout=10_000)
                assert visited == [(path + "/shell", 200), (path, 200)]
            finally:
                await browser.close()


@pg
@pytest.mark.parametrize(
    "case", ["list", "telegram", "ended", "busy", "unsaved", "phone", "no_chat", "off", "agent", "open"]
)
async def test_page_approval_from_any_client(
    world,
    db,
    brain,  # noqa: F811
    heart,
    cognitive,  # noqa: F811
    case,
    monkeypatch,
):
    from test_owner_chat import FakeRunner, until

    from nous.api import owner_chat
    from nous.api.owner_guard import DEVICE_TOKEN_HEADER, DEVICE_TOKEN_PREFIX
    from nous.storage.models import ChatMessage

    w = world
    w.st.companion_chat_enabled = case != "off"
    runner = FakeRunner()
    app = create_app(
        runner,
        brain,
        heart,
        cognitive,
        db,
        w.st,
        surface_service=w.service,
        action_router=ActionRouter(db, w.st, w.service),
    )
    chat = app.state.owner_chat
    origin = "agent" if case == "agent" else "chat"
    sid = (await publish(w.service, Publish(**ARGS), origin=origin, session_id="example"))["surface_id"]
    (surface,) = await w.surfaces()
    if case in ("telegram", "ended"):
        async with db.session() as s:
            s.add(
                ChatMessage(
                    agent_id=w.st.agent_id,
                    role="assistant",
                    origin="telegram",
                    session_id="example",
                    status="done",
                    parts=[{"type": "surface", "surface_id": sid}],
                )
            )
            await s.commit()
        if case == "ended":
            await chat.start_new("companion", None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.invalid") as c:

        async def press(nonce=surface.nonce):
            option = "open" if case == "open" else "card"
            body = _body("approval.choose", sid, nonce=nonce, context={"optionId": option})
            return await c.post("/a2ui/action", json=body)

        assert (await press()).status_code in (401, 403)
        if case in ("no_chat", "phone"):
            device = SimpleNamespace(id=uuid.uuid4(), chat_allowed=case == "phone")
            monkeypatch.setattr(chat._guard, "_devices", SimpleNamespace(verify=AsyncMock(return_value=device)))
            c.headers.update({DEVICE_TOKEN_HEADER: DEVICE_TOKEN_PREFIX + "a" * 43})
        else:
            c.headers.update(OWNER_HEADERS)
        assert (await press("bad")).status_code >= 400
        if case in ("busy", "unsaved"):
            with monkeypatch.context() as m:
                if case == "busy":
                    m.setattr(owner_chat, "WAITING_MAX", 0)
                else:
                    m.setattr(chat, "send", AsyncMock(side_effect=owner_chat.NotSaved))
                failed = await press()
                assert failed.status_code == 422
                assert failed.json()["error"]["message"] == "Nous is still answering. Try again in a moment."
                assert not runner.calls and len(await w.surfaces()) == 1

        response = await press()
        assert response.status_code == 200, response.text
        assert (await press()).status_code == 404
        if case in ("agent", "off", "no_chat"):
            assert response.json()["message"] == "Noted. Nous will not open this page."
            assert not runner.calls
        elif case == "open":
            assert not runner.calls
            assert [s.kind for s in await w.surfaces()] == ["page"]
        else:
            await until(lambda: runner.calls)
            (call,) = runner.calls
            assert (call[0] == "example") == (case == "telegram")
            assert call[1] == "Use a card instead of the page 'Report'."
            assert call[2]["suggested_step"] is True
            async with db.session() as s:
                asked = await s.scalar(select(ChatMessage).where(ChatMessage.client_key == f"card:page:{sid}"))
                assert asked.origin == ("phone" if case == "phone" else "companion")
                assert asked.parts == [{"type": "text", "text": call[1], "suggested": True}]
    await chat.close()


@pg
async def test_semantic_check_includes_only_display_text_from_model_and_sources(world):
    w = world
    w.service.page_sources = SimpleNamespace(resolve=AsyncMock(return_value={"series": [{"caption": "Forecast"}]}))
    await w.send(
        data_model={
            "secretKey": [{"taskId": "not prose", "id": "token", "value": "Evening"}],
            "count": 314159,
            "ids": ["opaque"],
            "ref": str(uuid.uuid4()),
        },
        data_sources=[{"key": "series", "source": "subtasks"}],
        dry_run=True,
    )
    all_text, meaning = w.rules.await_args.args
    assert "Forecast" in meaning and "Evening" in meaning and "Example" in meaning
    for value in ("secretKey", "not prose", "token", "314159", "opaque", "caption", "subtasks"):
        assert value in all_text and value not in meaning
    with pytest.raises(PageError, match="too much text data"):
        await w.send(data_model={"words": "x" * 47999})
    assert w.trial.await_count == 1


@pg
async def test_approval_checks_the_saved_data_text_again(world, db):
    w = world
    await w.send(data_model={"text": "Check this saved value"})
    (prompt,) = await w.surfaces()
    w.rules.side_effect = lambda source, meaning: "Check this saved value" in meaning
    body = _body("approval.choose", prompt.surface_id, nonce=prompt.nonce, context={"optionId": "open"})
    code, _ = await ActionRouter(db, w.st, w.service).handle(body, content_type="application/json", owner_verified=True)
    assert code == 422
    assert [s.kind for s in await w.surfaces()] == ["approval_gate"]


@pg
async def test_refresh_checks_new_text_with_fixed_content_before_patching(world, db):
    w = world
    w.st.a2ui_page_cards_ask_first = False
    w.service.page_sources = SimpleNamespace(
        resolve=AsyncMock(
            side_effect=[
                {"reports": ["Initial"]},
                {"reports": [{"name": "Updated"}]},
                {"reports": ["x" * 47990]},
            ]
        )
    )
    await w.send(data_model={"label": "Fixed"}, data_sources=[{"key": "reports", "source": "subtasks"}])
    (page,) = await w.surfaces()
    router = ActionRouter(db, w.st, w.service)
    w.rules.side_effect = lambda source, meaning: "Updated" in meaning
    body = {
        "callAgentFunction": {
            "surfaceId": page.surface_id,
            "functionCallId": "live",
            "callFunction": {"call": "app.refresh"},
        },
        "metadata": {"extensions": {"com_nous_nonce": page.nonce}},
    }
    code, _ = await router.handle_call(body, content_type="application/json")
    assert code >= 400
    _, meaning = w.rules.await_args.args
    assert all(word in meaning for word in ["Example", "Fixed", "Updated"]) and "Initial" not in meaning
    code, result = await router.handle_call(body, content_type="application/json")
    assert code >= 400 and "too much text data" in str(result)
    (same,) = await w.surfaces()
    assert same.data_model["reports"] == ["Initial"]


@pg
@pytest.mark.parametrize("case", ["chat", "list", "running", "ended", "background", "failure", "other_turn"])
async def test_approved_page_replaces_its_own_chat_prompt(
    world,
    db,
    brain,  # noqa: F811
    heart,
    cognitive,  # noqa: F811
    case,
    monkeypatch,
    caplog,
):
    from nous.storage.models import ChatMessage

    w = world
    w.st.companion_chat_enabled = True

    def application():
        return create_app(
            MockAgentRunner(),
            brain,
            heart,
            cognitive,
            db,
            w.st,
            surface_service=w.service,
            action_router=ActionRouter(db, w.st, w.service),
        )

    app = application()
    chat = app.state.owner_chat
    turn = await chat._begin("companion", "Make a report.")
    turn.activity = "thinking"
    turn.write("Before")
    origin = "agent" if case == "background" else "chat"
    session_id = None if case == "background" else turn.session_id
    sid = (await publish(w.service, Publish(**ARGS), origin=origin, session_id=session_id))["surface_id"]
    (prompt,) = await w.surfaces()
    turn.write("After")
    if case != "running":
        await chat.finish(turn, "done")
    if case == "ended":
        await chat.start_new("companion")
    if case == "other_turn":
        later = await chat._begin("companion", "Something else.")
        later.activity = "thinking"
        assert later.session_id == turn.session_id
    if case == "list":
        # A fresh process has no active reader to register the chat's listeners.
        w.service.push_listeners.clear()
        w.service.page_listeners.clear()
        w.service.close_listeners.clear()
        await chat.close()
        app = application()
        chat = app.state.owner_chat

    original = [{"type": "surface", "surface_id": sid, "title": "Report", "kind": "approval_gate"}]
    async with db.session() as s:
        other = ChatMessage(agent_id="other", role="assistant", origin="companion", parts=original)
        s.add(other)
        await s.commit()
        other_id = other.id
    if case == "chat":
        before = await chat.page()
        assert before["messages"][-1]["parts"][1]["surface_id"] == sid
    if case == "failure":

        def failed_session():
            raise RuntimeError("private error text")

        monkeypatch.setattr(chat, "_db", SimpleNamespace(session=failed_session))

    body = _body("approval.choose", sid, nonce=prompt.nonce, context={"optionId": "open"})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.invalid") as c:
        answer = await c.post("/a2ui/action", json=body, headers=OWNER_HEADERS)
        assert answer.status_code == 200, answer.text
    (page,) = await w.surfaces()
    assert page.kind == "page"
    part = {"type": "surface", "surface_id": page.surface_id, "title": "Report", "kind": "page"}
    if case == "chat":
        poll = await chat.page(after=turn.id, seen=before["rev"])
        assert poll["reset"] and poll["messages"][-1]["parts"][1] == {**part, "state": "open"}
    if case == "failure":
        assert "approved page could not replace" in caplog.text and "private error text" not in caplog.text
    if case == "running":
        assert turn.parts[1] == part
        turn.write("More")
        await chat.finish(turn, "done")
    if case == "other_turn":
        assert not later.parts
        await chat.finish(later, "done")
    async with db.session() as s:
        assert (await s.get(ChatMessage, other_id)).parts == original
        parts = (await s.get(ChatMessage, turn.id)).parts
        if case == "failure":
            assert parts[1]["surface_id"] == sid
        elif case == "background":
            assert not any(p["type"] == "surface" for p in parts)
        else:
            assert parts[1] == part
            assert parts[0]["text"] == "Before" and parts[2]["text"].startswith("After")
        await s.delete(await s.get(ChatMessage, other_id))
        await s.commit()

    if case == "chat":
        next_turn = await chat._begin("companion", "Update it.")
        next_turn.activity = "thinking"
        await publish(w.service, Publish(**ARGS), origin="chat", session_id=next_turn.session_id)
        assert next_turn.parts == [part]
        await chat.finish(next_turn, "done")
    await chat.close()
