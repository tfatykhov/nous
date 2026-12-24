"""Pictures of Nous's browser in the owner's chat, through the real routes, dispatcher and database. The browser and
its model are stand-ins; a run in Chromium is the last test."""

import asyncio
import functools
import json
import re
from contextlib import asynccontextmanager

import pytest
from test_browser_task import (  # noqa: F401  (fixtures)
    FakeApi,
    ViewedExecutor,
    _response,
    _text,
    _tool_use,
    loopback_allowed,
    needs_chromium,
    site,
)
from test_entry_gate_routes import _send
from test_owner_chat_whole import HEADERS, World, ev

from nous.api.tools import ToolDispatcher
from nous.browser import tools as browser_tools
from nous.browser.loop import run_browser_task
from nous.browser.tools import register_browser_tools

PICTURE = b"\xff\xd8\xff made-up picture"
INPUT = {"goal": "Read the notes", "allowed_domains": ["example.com"], "start_url": "https://example.com/"}


@pytest.fixture
def world(db, tmp_path, monkeypatch):
    w = World(db)
    w.settings.workspace_dir = str(tmp_path / "workspace")
    w.folder = tmp_path / "workspace" / "browser-task"
    w.chat = w.app.state.owner_chat
    w.dispatcher = ToolDispatcher()
    register_browser_tools(w.dispatcher, w.settings)
    w.runner.set_dispatcher(w.dispatcher)
    w.runs, w.input, w.executor = 1, INPUT, ViewedExecutor(PICTURE)

    @asynccontextmanager
    async def factory(_allowlist, artifacts_dir):
        artifacts_dir.mkdir(parents=True)
        yield w.executor

    def api():
        return FakeApi(
            [_response(_tool_use("find", {"query": "x"})), _response(_text("Read it."), stop_reason="end_turn")]
        )

    async def run(*args, **kw):
        answers = api()

        async def think(payload):
            await asyncio.sleep(0.05)  # a picture is taken meanwhile
            return await answers(payload)

        return await run_browser_task(*args, **kw, call_api=think, browser_factory=factory)

    monkeypatch.setattr(browser_tools, "run_browser_task", run)

    async def script(model, last):
        if len(model.calls) % (w.runs + 1):
            yield ev("tool_start", tool_name="browser_task", tool_id=f"b{len(model.calls)}", block_index=0)
            yield ev("tool_input_delta", json.dumps(w.input), block_index=0)
            yield ev("block_stop", block_index=0)
            yield ev("done", stop_reason="tool_use")
        else:
            yield ev("text_delta", "Done.")
            yield ev("done", stop_reason="end_turn")

    w.model.script = script
    return w


async def get(w, path, headers=HEADERS):
    return await _send(w.app, "GET", "/conversation/" + path, headers=headers)


async def step(w, query="?views=1"):
    [found] = (await get(w, "messages" + query)).json()["messages"][-1]["steps"]["items"]
    return found


@pytest.mark.asyncio
async def test_two_joined_runs_are_both_in_the_step_and_only_when_asked(world):
    w = world
    w.runs = 2
    await w.say("Look")
    await w.settled()
    shown = await step(w)
    runs = sorted(p.name for p in w.folder.iterdir())
    assert shown["count"] == 2 and sorted(v["run"] for v in shown["views"]) == runs and len(runs) == 2
    assert all(v["count"] == len(list((w.folder / v["run"]).glob("view-*.jpg"))) for v in shown["views"])
    for old in ("", "?views=true"):
        assert await step(w, old) == {k: v for k, v in shown.items() if k != "views"}


@pytest.mark.asyncio
async def test_a_picture_wakes_the_waiting_client(world):
    w = world
    hold, original = asyncio.Event(), w.executor.execute

    async def execute(name, input_):
        if name == "find":
            await hold.wait()
        return await original(name, input_)

    w.executor.execute = execute
    delivery = w.chat.delivery
    before = []

    def noted(turn, **kw):
        made = delivery(turn, **kw)
        view = made.view
        object.__setattr__(made, "view", lambda run, count: (before.append(w.chat._rev), view(run, count)))
        return made

    w.chat.delivery = noted
    await w.say("Look")
    async with asyncio.timeout(5):
        while not before:
            await asyncio.sleep(0.01)
    page = (await get(w, "messages?views=1")).json()
    [running] = page["messages"][-1]["steps"]["items"]
    assert running["state"] == "running" and running["views"][0]["count"] == 1
    assert w.chat._rev > before[0]
    # The picture of a run that is still going is served, before anything is saved of it.
    assert (await get(w, f"views/{running['views'][0]['run']}/1")).content == PICTURE
    hold.set()
    await w.settled()


@pytest.mark.asyncio
async def test_pictures_are_served_to_the_owner_only_and_go_with_the_run(world, db, tmp_path):
    w = world
    await w.say("Look")
    await w.settled()
    [view] = (await step(w))["views"]
    path = f"views/{view['run']}/{view['count']}"
    r = await get(w, path)
    assert r.status_code == 200 and r.content == PICTURE and r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"].startswith("private") and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert (await get(w, path, {})).status_code == 403
    # A run that no step names, though its folder and picture are there.
    stranger = w.folder / "0123456789ab"
    stranger.mkdir()
    (stranger / "view-001.jpg").write_bytes(PICTURE)
    for wrong in (
        "views/0123456789ab/1",
        f"views/{view['run']}/{view['count'] + 1}",
        f"views/{view['run']}/0",
        f"views/{view['run']}/01",
        f"views/{view['run']}/{view['count']}%0A",
        f"views/{view['run'].upper()}G/1",
        "views/%2e%2e/1",
        f"views/{view['run']}/final.png",
    ):
        assert (await get(w, wrong)).status_code == 404, wrong
    other = World(db)
    other.settings.workspace_dir = w.settings.workspace_dir
    assert (await get(other, path)).status_code == 404
    for file in (w.folder / view["run"]).iterdir():
        file.unlink()
    (w.folder / view["run"]).rmdir()
    assert (await get(w, path)).status_code == 410


@pytest.mark.asyncio
async def test_nothing_of_the_pictures_reaches_the_main_model(world):
    w = world
    await w.say("Look")
    await w.settled()
    with_pictures = len(w.model.payloads)
    assert (await step(w))["views"]
    await w.say("And now?")
    await w.settled()
    told = json.dumps(w.model.payloads)
    for trace in ("view-", "views", ".jpg", "image/jpeg", "made-up picture"):
        assert trace not in told, trace
    assert not re.search(r'"type": "image"', told)
    # A chat turn from Telegram: the same tool result but for the run's id, and no pictures at all.
    taken = w.executor.taken
    await w.telegram("Look", "s1")
    await w.settled()
    results = [
        re.sub("run_id: [0-9a-f]{12}", "", str(block["content"]))
        for payload in w.model.payloads
        for message in payload["messages"][-1:]
        if isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "tool_result"
    ]
    assert with_pictures and len(results) == 3 and len(set(results)) == 1
    assert w.executor.taken == taken and "views" not in await step(w)


@needs_chromium
@pytest.mark.asyncio
async def test_a_real_run_against_a_local_page(world, site, loopback_allowed, monkeypatch):  # noqa: F811
    w = world
    url, _ = site
    w.input = {"goal": "Read", "allowed_domains": ["127.0.0.1"], "start_url": f"{url}/second.html"}

    async def think(payload):
        await asyncio.sleep(1.1)
        turns = len(payload["messages"])
        if turns < 4:
            return _response(_tool_use("navigate", {"url": f"{url}/img.html"}))
        return _response(_text("Read it."), stop_reason="end_turn")

    monkeypatch.setattr(browser_tools, "run_browser_task", functools.partial(run_browser_task, call_api=think))
    await w.say("Look")
    async with asyncio.timeout(60):
        while not w.begun <= w.ended:
            await asyncio.sleep(0.05)
    [view] = (await step(w))["views"]
    assert view["count"] >= 2
    for n in range(1, view["count"] + 1):
        picture = await get(w, f"views/{view['run']}/{n}")
        assert picture.status_code == 200 and picture.content[:3] == b"\xff\xd8\xff"
