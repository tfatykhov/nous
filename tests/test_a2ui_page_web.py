"""F130. Set F130_WEB_BUILD to the built dashboard directory to exercise the real companion in Chromium."""

import base64
import mimetypes
import os
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

import pytest
from f099_support import OWNER_HEADERS
from httpx import ASGITransport, AsyncClient
from test_a2ui_pages import brain, cognitive, world  # noqa: F401

from nous.a2ui import page_checks
from nous.a2ui.actions import ActionRouter
from nous.a2ui.page_publish import Publish, publish
from nous.a2ui.sources import SourceRegistry
from nous.api.autonomy_dashboard import get_autonomy_data
from nous.api.autonomy_routes import setting_row
from nous.api.guard_dashboard import get_guard_data
from nous.api.rest import create_app
from nous.autonomy import registry
from nous.autonomy.store import AutonomyStore

TRIAL = page_checks.trial
ROOT = Path(__file__).resolve().parents[1]


def lab():
    font = ROOT / "android/app/src/main/res/font/archivo.ttf"
    html = (ROOT / "tests/fixtures/a2ui/page-lab.html").read_text()
    return html.replace("__ARCHIVO__", base64.b64encode(font.read_bytes()).decode())


def large():
    html = "<html><body>Large page<!--{}--><script>nous.ready()</script></body></html>"
    return html.format("a" * (4_999_999 - len(html.format(""))))


def test_self_contained_fixtures():
    assert len(large().encode()) == 4_999_999
    assert len(page_checks.Document().parse(lab()).modules) == 2
    assert page_checks.Document().parse(large()).hashes


@pytest.mark.postgres_only
@pytest.mark.skipif(not os.environ.get("F130_WEB_BUILD"), reason="requires the built companion and Chromium")
async def test_page_in_companion(world, db, brain, heart, cognitive, monkeypatch, tmp_path):  # noqa: F811
    from playwright.async_api import async_playwright
    from test_owner_chat import FakeRunner

    from nous.browser.session import CHROMIUM_ARGS, _browser_user_launch

    w = world
    dist = Path(os.environ["F130_WEB_BUILD"]).resolve()
    captures = Path(os.environ.get("F130_CAPTURE", tmp_path))
    w.st.a2ui_page_cards_ask_first = False
    monkeypatch.setattr(page_checks, "trial", TRIAL)

    async def sample_value(params):
        return 42

    w.service.page_sources = SourceRegistry()
    w.service.page_sources.register("subtasks", sample_value)
    w.path.write_text(lab())
    sample = await w.send(
        title="Page lab",
        summary="Check graphics, motion and live data in a self-contained page.",
        reason="The drawing needs a canvas and a worker.",
        data_sources=[{"key": "value", "source": "subtasks"}],
        links=[{"id": "guide", "label": "Guide", "url": "https://example.invalid/guide"}],
    )
    sid = sample["surface_id"]
    w.path.write_text(large())
    start = perf_counter()
    big = await w.send(
        title="Size and timing",
        summary="Measure startup with a five-megabyte document.",
        reason="Measure the full page loading time.",
        dedup_key="large",
    )
    print(f"4,999,999 bytes publication {perf_counter() - start:.3f}s")
    w.st.a2ui_page_cards_ask_first = True
    w.path.write_text("<html><script>nous.ready()</script></html>")
    approval = await w.send(
        title="Motion study",
        reason="A canvas can show how the shapes move.",
        summary="Explore an animated pattern of moving shapes.",
        dedup_key="motion",
    )
    store = AutonomyStore(db, w.st)
    app = create_app(
        FakeRunner(),
        brain,
        heart,
        cognitive,
        db,
        w.st,
        surface_service=w.service,
        action_router=ActionRouter(db, w.st, w.service),
    )
    origin = "https://companion.invalid"
    base = origin + "/dashboard/v2/"
    async with db.session() as s:
        dashboard = await get_autonomy_data(s, w.st.agent_id)
        dashboard["guards"] = await get_guard_data(s, w.st, 7)
    dashboard["job_fixes"] = {"enabled": False, "jobs": []}
    rows = [
        setting_row(store, s, None)
        for s in registry.SETTINGS
        if s.key.startswith("a2ui_page") or s.key == "a2ui_max_live_pages"
    ]
    async with AsyncClient(transport=ASGITransport(app=app), base_url=origin) as client:

        async def serve(route):
            url = route.request.url
            path = urlsplit(url).path
            if not url.startswith(origin + "/"):
                return await route.abort()
            if path.startswith("/dashboard/v2/"):
                file = (dist / (path.removeprefix("/dashboard/v2/") or "index.html")).resolve()
                if file.is_relative_to(dist) and file.is_file():
                    return await route.fulfill(path=file, content_type=mimetypes.guess_type(file)[0] or "text/plain")
            if path == "/dashboard/autonomy":
                return await route.fulfill(json=dashboard)
            if path == "/autonomy/settings":
                return await route.fulfill(json=dict(enabled=True, loaded=True, kill_switch=False, settings=rows))
            if (path.startswith("/a2ui/") and path != "/a2ui/stream") or path.startswith("/conversation/messages"):
                response = await client.request(
                    route.request.method,
                    url,
                    content=route.request.post_data_buffer,
                    headers={**OWNER_HEADERS, "user-agent": "Chrome/156.0", "content-type": "application/json"},
                )
                return await route.fulfill(
                    status=response.status_code, headers=dict(response.headers), body=response.content
                )
            return await route.fulfill(json={"enabled": False}, status=404 if path.startswith("/conversation") else 200)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=CHROMIUM_ARGS, **_browser_user_launch(p))
            try:
                for width in (390, 1254):
                    tab = await browser.new_page(
                        viewport={"width": width, "height": 930},
                        user_agent="Chrome/156.0",
                        service_workers="block",
                        reduced_motion="reduce",
                    )
                    tab.set_default_timeout(8000)
                    await tab.route("**/*", serve)
                    await tab.add_init_script("""
                        if (window===top) {
                          window.pongs=0;
                          window.addEventListener('message', e=>{
                            if(e.data?.type==='pong' && window.drop){window.pongs++;e.stopImmediatePropagation()}
                          },true);
                        }
                    """)
                    await tab.add_init_script("""window.EventSource=class {
                        constructor(){setTimeout(()=>this.onopen?.(),20)} addEventListener(){} close(){}
                    };""")
                    tab.on("pageerror", lambda e: print("script:", str(e)[:120]))

                    async def shot(name):
                        await tab.wait_for_timeout(250)
                        await tab.screenshot(path=captures / f"{name}-{width}.png")

                    async def go(card_id):
                        await tab.goto(base + "companion.html#/s/" + card_id)
                        await tab.get_by_role("button", name="Open", exact=True).first.click()

                    await tab.goto(base + "companion.html#/s/" + approval["surface_id"])
                    await tab.get_by_text("Why a page:", exact=False).first.wait_for()
                    await shot("approval")
                    await tab.goto(base + "companion.html")
                    await tab.get_by_text("Check graphics", exact=False).scroll_into_view_if_needed()
                    await shot("list")
                    assert not tab.frames[1:]
                    await go(sid)
                    frame = tab.frame_locator("iframe").frame_locator("iframe")
                    await frame.get_by_text("Live sample · 42").wait_for()
                    await shot("open")
                    assert await frame.locator(".score").text_content() == "21 / 21"
                    await tab.get_by_role("button", name="Full screen", exact=True).click()
                    await shot("full")
                    await frame.get_by_role("button", name="Open guide").click()
                    await tab.get_by_text("https://example.invalid/guide", exact=True).wait_for()
                    await tab.get_by_role("button", name="Cancel", exact=True).click()
                    await frame.get_by_role("button", name="Report sample error").click()
                    await tab.get_by_role("alert").filter(has_text="Sample report").wait_for()
                    # Ignore pongs at the receiving window to exercise the watchdog without freezing Chromium.
                    await tab.evaluate("window.drop=true")
                    await tab.get_by_text("This page stopped responding").wait_for(timeout=26000)
                    assert await tab.evaluate("window.pongs") >= 3
                    await shot("stopped")
                    await tab.reload()
                    await tab.get_by_role("button", name="Open", exact=True).wait_for()
                    assert not tab.frames[1:]
                    await tab.add_init_script("Object.defineProperty(navigator, 'userAgent', {get:()=> 'Firefox/156'})")
                    await tab.reload()
                    await tab.get_by_text("Open this in Chrome or Edge").wait_for()
                    await shot("unsupported")
                    await tab.set_viewport_size({"width": width, "height": 1440 if width == 390 else 1050})
                    await tab.goto(base + "#/settings")
                    await tab.get_by_text("Companion app", exact=True).click()
                    await tab.get_by_text("Time to publish a page", exact=True).first.wait_for()
                    await shot("settings")
                    await tab.set_viewport_size({"width": width, "height": 930})
                    await tab.goto(base + "#/autonomy")
                    await tab.locator("#views-title").scroll_into_view_if_needed()
                    await tab.get_by_text("View reasons", exact=True).click()
                    await tab.locator("#views-title").evaluate(
                        "e=>e.closest('section').scrollIntoView({block:'center'})"
                    )
                    await shot("dashboard")
                    await tab.close()
                tab = await browser.new_page(user_agent="Chrome/156.0", service_workers="block")
                await tab.route("**/*", serve)
                await tab.add_init_script("window.EventSource=class {addEventListener(){} close(){}}")
                await tab.goto(base + "companion.html#/s/" + big["surface_id"])
                button = tab.get_by_role("button", name="Open", exact=True)
                await button.wait_for()
                start = perf_counter()
                await button.click()
                await tab.frame_locator("iframe").frame_locator("iframe").get_by_text("Large page").wait_for()
                await tab.get_by_text("Opening page…").wait_for(state="hidden")
                print(f"4,999,999 bytes start {perf_counter() - start:.3f}s")
                await check_heights(tab)
                await tab.close()
                await check_page_questions(browser, app.state.owner_chat, w, serve, base, captures, monkeypatch)
                await check_chat_page(browser, app.state.owner_chat, w, serve, base, captures, monkeypatch)
                await check_live_page(browser, w, serve, base, captures)
            finally:
                await browser.close()
                await store.close()


async def check_heights(tab):
    """Use the live helper, nested frames and real companion layout, including the 320 px minimum."""
    body = tab.frame_locator("iframe").frame_locator("iframe").locator("body")
    outer = tab.locator("iframe")

    async def size():
        return await outer.evaluate("frame => frame.clientHeight")

    async def style(css, expected):
        await body.evaluate("(body, css) => body.style.cssText = css", css)
        await tab.wait_for_function("h => document.querySelector('iframe').clientHeight === h", arg=expected)
        await tab.wait_for_timeout(350)
        assert await size() == expected

    await style("min-height:100vh", 336)
    await style("margin:0; padding:20px; min-height:100vh", 376)
    await style("margin:0; height:900px", 900)
    await style("margin:0; height:470px", 470)
    await tab.get_by_role("button", name="Full screen", exact=True).click()
    assert await size() != 470
    await tab.get_by_role("button", name="Exit full screen").click()
    await tab.wait_for_timeout(350)
    assert await size() == 470
    await style("margin:0; height:50px", 320)


async def check_chat_page(browser, chat, w, serve, base, captures, monkeypatch):
    from nous.api import owner_chat

    monkeypatch.setattr(owner_chat, "WAIT_SECONDS", 1)
    w.st.companion_chat_enabled = True
    w.path.write_text(lab())
    for width in (390, 1254):
        await chat.start_new("companion")
        turn = await chat._begin("companion", "Can you show how the browser runs the drawing checks?")
        turn.activity = "thinking"
        turn.write("Here’s a page with 21 checks and a live sample.")
        request = Publish(
            file_path="page.html",
            title="Page lab",
            summary="Check graphics, motion and live data in a self-contained page.",
            reason="The drawing needs a canvas and a worker.",
            dedup_key=f"lab-chat-{width}",
            data_sources=[{"key": "value", "source": "subtasks"}],
        )
        await publish(w.service, request, origin="chat", session_id=turn.session_id)
        await chat.finish(turn, "done")
        tab = await browser.new_page(
            viewport={"width": width, "height": 930},
            user_agent="Chrome/156.0",
            service_workers="block",
            reduced_motion="reduce",
        )
        tab.set_default_timeout(7000)
        await tab.route("**/*", serve)
        await tab.add_init_script("""window.EventSource=class extends EventTarget {
          constructor(){super();window.events=this;setTimeout(()=>this.onopen?.(),20)} close(){}
        };""")
        await tab.goto(base + "companion.html#/chat")
        reply = tab.locator(".reply").filter(has_text="21 checks")
        approve = reply.get_by_role("button", name="Open page", exact=True)
        await approve.wait_for()
        await tab.wait_for_timeout(600)
        await tab.screenshot(path=captures / f"before-{width}.png")
        queue = w.service.subscribe()
        try:
            async with tab.expect_response("**/a2ui/action") as response:
                await approve.click()
            assert (await response.value).ok
            while not queue.empty():
                seq, envelope = queue.get_nowait()
                await tab.evaluate(
                    """([id, message])=>window.events.dispatchEvent(new MessageEvent('a2ui',
                    {lastEventId:String(id),data:JSON.stringify(message)}))""",
                    [seq, envelope],
                )
        finally:
            w.service.unsubscribe(queue)
        show = reply.get_by_role("button", name="Open", exact=True)
        await show.wait_for()
        assert not tab.frames[1:]
        await tab.wait_for_timeout(250)
        await tab.screenshot(path=captures / f"after-{width}.png")
        await tab.reload()
        await tab.set_viewport_size({"width": width, "height": 1970 if width == 390 else 1220})
        await show.click()
        inner = tab.frame_locator("iframe").frame_locator("iframe")
        await inner.get_by_text("Live sample · 42").wait_for()
        await tab.wait_for_timeout(350)
        await tab.screenshot(path=captures / f"chat-open-{width}.png")
        later = await chat._begin("companion", "Update the drawing.")
        later.activity = "thinking"
        await publish(w.service, request, origin="chat", session_id=later.session_id)
        await chat.finish(later, "done")
        await reply.get_by_text("Shown again further down.").wait_for()
        await tab.close()
    await chat.close()


async def check_live_page(browser, w, serve, base, captures):
    async def sample(params):
        nonlocal count
        count += 1
        if count > 2:
            raise RuntimeError("Sample source offline")
        return count + 4

    async def goal(params):
        return "Check the planting trays"

    w.service.page_sources.register("schedules", sample)
    w.service.page_sources.register("facts_search", goal)
    w.path.write_text("""<!doctype html><html><style>
    body{margin:0;background:#edf5eb;color:#153630;font:16px system-ui;padding:26px;border-radius:14px}
    h1{margin:0;font-size:24px} strong{font-size:46px;display:block;margin-top:18px}
    progress{width:100%;accent-color:#237150} p{margin-bottom:0}
    </style><body><h1>Greenhouse rounds</h1><strong></strong> checks scheduled
    <progress max="8"></progress><p>Next round</p><b>See the garden notes</b>
    <script>
    nous.onData(model=>{
      document.querySelector('strong').textContent=model.count;
      document.querySelector('progress').value=model.count;
    });
    nous.ready();
    nous.query('note',{q:'garden'}).then(note=>document.querySelector('b').textContent=note).catch(()=>{});
    </script></body></html>""")
    for width in (390, 1254):
        count = 0
        pending = await w.send(
            title="Garden planner",
            summary="Today’s rounds and the next task from your notes.",
            reason="Track the rounds on a custom progress display.",
            dedup_key=f"garden-{width}",
            data_sources=[{"key": "count", "source": "schedules"}],
            refresh_seconds=15,
            queries=[
                {
                    "source": "facts_search",
                    "id": "note",
                    "example": {"q": "garden"},
                    "inputs": {"q": {"type": "text", "max_length": 20}},
                }
            ],
        )
        tab = await browser.new_page(
            viewport={"width": width, "height": 930},
            user_agent="Chrome/156.0",
            service_workers="block",
            reduced_motion="reduce",
        )
        tab.set_default_timeout(22000)
        await tab.route("**/*", serve)
        await tab.add_init_script("""window.EventSource=class extends EventTarget {
          constructor(){super();window.events=this;setTimeout(()=>this.onopen?.(),20)} close(){}
        };""")

        async def shot(stage):
            await tab.wait_for_timeout(650)
            await tab.screenshot(path=captures / f"live-{stage}-{width}.png")

        url = base + "companion.html#/s/"
        await tab.goto(url + pending["surface_id"])
        await tab.get_by_text("This page can read:", exact=False).first.wait_for()
        await shot("ask")
        async with tab.expect_response("**/a2ui/action") as response:
            await tab.get_by_role("button", name="Allow", exact=True).first.click()
        assert (await response.value).ok
        sid = next(
            s.surface_id for s in await w.surfaces() if s.title == "Garden planner" and s.dedup_key.endswith(str(width))
        )
        await tab.goto(url + sid)
        await tab.reload()
        await tab.get_by_text("Reads: Your tasks", exact=False).first.wait_for()
        await shot("closed")
        queue = w.service.subscribe()
        try:
            await tab.get_by_role("button", name="Open", exact=True).first.click()
            frame = tab.frame_locator("iframe").frame_locator("iframe")
            await frame.get_by_text("Check the planting trays").wait_for()
            assert (await frame.locator("strong").text_content()) == "5"
            async with tab.expect_response("**/a2ui/call") as response:
                pass
            assert (await response.value).ok
            seq, envelope = queue.get_nowait()
            assert envelope["updateDataModel"]["value"]["count"] == 6
            await tab.evaluate(
                """([id, message])=>window.events.dispatchEvent(new MessageEvent('a2ui',
                {lastEventId:String(id),data:JSON.stringify(message)}))""",
                [seq, envelope],
            )
            await frame.get_by_text("6", exact=True).wait_for()
            await shot("updated")
            await tab.get_by_text("Could not update.", exact=False).first.wait_for()
            await frame.get_by_text("6", exact=True).wait_for()
            await shot("failed")
        finally:
            w.service.unsubscribe(queue)
            await tab.close()


async def check_page_questions(browser, chat, w, serve, base, captures, monkeypatch):
    import asyncio

    from test_owner_chat import ev

    from nous.api import owner_chat

    ready = asyncio.Event()
    answer = "The irrigation timer needs a battery. Replace it before the next round."

    async def script(sid, text):
        await ready.wait()
        yield ev("text_delta", answer)
        yield ev("done")

    w.st.companion_chat_enabled = True
    w.st.a2ui_page_cards_ask_first = False
    monkeypatch.setattr(owner_chat, "WAIT_SECONDS", 1)
    w.path.write_text("""<!doctype html><html><style>
    body{background:var(--bg);color:var(--text);font:16px/1.5 system-ui;padding:20px;margin:0;border-radius:14px}
    h1{font-size:23px;margin:0} button{font:inherit;padding:10px;border:1px solid var(--border);
    color:var(--text);background:var(--surface);border-radius:10px;margin:4px}
    p{margin:10px 0 16px} output{display:block;margin-top:18px}
    </style><body><h1>Watering system</h1><p>2 of 3 checks complete</p>
    <button id="long">Review all checks</button><button id="short">What is blocking watering?</button>
    <canvas width="200" height="40"></canvas>
    <output></output><script>
    const canvas=document.querySelector('canvas'), ink=canvas.getContext('2d');
    ink.fillStyle='#478d6c';ink.fillRect(6,14,124,12);ink.fillRect(136,14,58,12);
    for (const type of ['mousedown','touchstart','pointerdown'])
      canvas.addEventListener(type,e=>e.preventDefault(),{passive:false});
    canvas.addEventListener('pointerup',()=>ask('Which check is left?'));
    const out=document.querySelector('output');
    const ask=text=>{out.textContent='Waiting for Nous…';nous.ask(text).then(a=>out.textContent=a.text)
      .catch(e=>out.textContent=e.code==='cancelled'?'Cancelled':'Open the chat for help.');};
    document.querySelector('#long').addEventListener('click',()=>ask(
      ('Please review each of the garden checks. What still needs attention before watering?\\n'+
       'The first tray has enough water. The second tray is ready to plant. The timer needs a check. '
         .repeat(5)).slice(0,500)));
    document.querySelector('#short').addEventListener('click',()=>
      ask(' \\r\\nWhat is blocking the next watering round?\\r '));
    nous.ask('Automatic').catch(e=>document.body.dataset.helper=e.code);
    addEventListener('message',e=>{
      if(e.data?.type==='init')top.postMessage({type:'ask',id:899,text:'On open'},'*');
      if(e.data?.id===899)document.body.dataset.open=e.data.code;
      if(e.data?.id===900)document.body.dataset.raw=e.data.code;
    });
    setTimeout(()=>top.postMessage({type:'ask',id:900,text:'No press'},'*'),5600);
    nous.ready();
    </script></body></html>""")
    sid = (
        await w.send(
            title="Greenhouse checks",
            summary="Review watering and ask about unfinished checks.",
            reason="Group the interactive garden checks.",
            can_ask=True,
            dedup_key="garden-ask",
        )
    )["surface_id"]
    monkeypatch.setattr(chat._runner, "script", script)
    for theme in ("light", "dark"):
        for width in (390, 1254):
            ready.clear()
            await chat.start_new("companion")
            tab = await browser.new_page(
                viewport={"width": width, "height": 820},
                color_scheme=theme,
                has_touch=width == 390,
                user_agent="Chrome/156.0",
                service_workers="block",
                reduced_motion="reduce",
            )
            tab.set_default_timeout(9000)
            await tab.route("**/*", serve)
            await tab.add_init_script("""if(window===top){
              window.EventSource=class extends EventTarget{
              constructor(){super();setTimeout(()=>this.onopen?.(),20)} close(){} };}""")

            async def shot(name):
                await tab.wait_for_timeout(220)
                await tab.screenshot(path=captures / f"ask-{name}-{theme}-{width}.png")

            try:
                await tab.goto(base + "companion.html#/s/" + sid)
                await tab.get_by_text("Can ask Nous.", exact=False).first.wait_for()
                await tab.get_by_role("link", name="Chat", exact=True).first.wait_for()
                await shot("closed")
                show = tab.get_by_role("button", name="Open", exact=True).first

                async def press(locator):
                    await (locator.tap() if width == 390 else locator.click())

                await press(show)
                frame = tab.frame_locator("iframe").frame_locator("iframe")
                dialog = tab.get_by_role("dialog", name="Send this to Nous?")
                await frame.locator('body[data-helper="refused"][data-open="refused"]').wait_for()
                if theme == "light":
                    await press(tab.get_by_role("button", name="Refresh", exact=True))
                    await tab.wait_for_timeout(6200)
                    await frame.locator('body[data-open="refused"][data-raw="refused"]').wait_for()
                    await press(frame.locator("canvas"))
                    await dialog.wait_for()
                    assert await dialog.locator("p").text_content() == "Which check is left?"
                    await tab.go_back()
                    await frame.get_by_text("Cancelled").wait_for()
                    await press(tab.get_by_role("button", name="Hide", exact=True))
                    await press(show)
                await tab.get_by_role("button", name="Full screen", exact=True).click()
                await press(frame.locator("#long"))
                await dialog.wait_for()
                assert len(await dialog.locator("p").text_content()) == 500
                assert await tab.evaluate("document.activeElement.textContent") == "Cancel"
                await shot("long")
                if width == 390:
                    await tab.set_viewport_size({"width": width, "height": 570})
                    more = dialog.get_by_text("More below")
                    await more.wait_for()
                    await dialog.locator("p").evaluate("p=>p.scrollTop=p.scrollHeight")
                    await more.wait_for(state="hidden")
                    await tab.set_viewport_size({"width": width, "height": 820})
                await tab.keyboard.press("Escape")
                await frame.get_by_text("Cancelled").wait_for()
                assert await tab.evaluate("document.activeElement.tagName") == "IFRAME"
                await tab.get_by_role("button", name="Exit full screen", exact=True).click()
                await tab.get_by_role("button", name="Hide", exact=True).click()
                await press(show)
                await tab.wait_for_timeout(1000)
                await press(frame.locator("#short"))
                await dialog.wait_for()
                assert await dialog.get_by_role("button", name="Send").is_disabled()
                assert await dialog.locator("p").text_content() == "What is blocking the next watering round?"
                await tab.wait_for_timeout(850)
                await shot("short")
                await dialog.get_by_role("button", name="Send").click()
                await tab.get_by_text("Nous is answering", exact=True).wait_for()
                await shot("waiting")
                ready.set()
                await frame.get_by_text(answer).wait_for()
                await shot("answer")
                await tab.goto(base + "companion.html#/chat")
                await tab.get_by_text("From the page “Greenhouse checks”", exact=True).last.wait_for()
                await tab.get_by_text(answer, exact=True).last.wait_for()
                await shot("chat")
            finally:
                ready.set()
                await tab.close()
    w.st.a2ui_page_cards_ask_first = True
