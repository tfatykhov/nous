"""Pictures of a computer that Nous uses through an external MCP server, in the owner's chat: through the real routes,
runner, dispatcher, MCP manager and database. The server is made up and its pictures are drawn here."""

import asyncio
import base64
import io
import json
import os
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent
from test_entry_gate_routes import _send
from test_mcp_client_manager import (  # noqa: F401 -- _restore_mcp_tools: autouse, unregisters what a test leaves
    FakeRegistry,
    _restore_mcp_tools,
    _settings,
    _tool,
)
from test_owner_chat_whole import HEADERS, World, ev, until

from nous.api import chat_screens
from nous.api.chat_screens import Screens, sweep
from nous.api.chat_steps import Steps
from nous.api.tools import ToolDispatcher
from nous.mcp_client import McpClientManager
from nous.mcp_client.config import ServerConfig
from nous.mcp_client.transport import ServerErrorReply

Image = pytest.importorskip("PIL.Image")
ANY = {"type": "object", "properties": {}}


def drawn(shade: int) -> str:
    out = io.BytesIO()
    Image.new("RGB", (320, 200), (shade, 90, 160)).save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


class Computer:
    """A made-up server that drives a computer. ``slow``: what its Screenshot waits for."""

    def __init__(self):
        self.calls, self.opened, self.running, self.together = [], 0, 0, 0
        self.slow = self.click = None
        self.look_error = None
        self.with_picture = False

    @asynccontextmanager
    async def connect(self, url, allow, *, auth=None):
        self.opened += 1
        yield SimpleNamespace(call_tool=self.call_tool)

    async def call_tool(self, name, arguments):
        self.calls.append((name, time.monotonic()))
        self.running += 1
        self.together = max(self.together, self.running)
        try:
            if name == "Screenshot":
                if self.slow is not None:
                    await self.slow.wait()
                if self.look_error is not None:
                    raise self.look_error
                return self.picture()
            if self.click is not None:
                await self.click.wait()
            if self.with_picture:
                return self.picture()
            return CallToolResult(content=[TextContent(type="text", text="ok")])
        finally:
            self.running -= 1

    def picture(self):
        n = min(255, 20 * len(self.calls))
        return CallToolResult(content=[ImageContent(type="image", data=drawn(n), mimeType="image/png")])

    @property
    def names(self):
        return [name for name, _ in self.calls]


def use(name, i):
    async def events():
        yield ev("tool_start", tool_name=name, tool_id=f"t{i}", block_index=0)
        yield ev("tool_input_delta", json.dumps({}), block_index=0)
        yield ev("block_stop", block_index=0)
        yield ev("done", stop_reason="tool_use")

    return events()


CLICK, LOOK = "mcp__desk__Click", "mcp__desk__Screenshot"


@pytest.fixture
async def make(db, tmp_path, monkeypatch):
    monkeypatch.setattr(chat_screens, "EVERY_SECONDS", 0.05)
    managers = []

    async def world(*, images=True, look="allow", gate=None):
        w = World(db)
        w.settings.workspace_dir = str(tmp_path / "workspace")
        w.chat = w.app.state.owner_chat
        w.chat.files.root = tmp_path / "volume"
        w.chat.files.root.mkdir()
        w.folder = w.chat.files.root / "screens"
        w.computer = Computer()
        w.dispatcher = ToolDispatcher()
        rows = [
            (
                ServerConfig(name="desk", url="https://desk.example.com/mcp", images=images, id=uuid4()),
                [_tool("desk", "Click", schema=ANY), _tool("desk", "Screenshot", look, schema=ANY)],
            )
        ]

        async def note(**_args):
            return {"content": [{"type": "text", "text": "noted"}]}

        w.dispatcher.register("list_decisions", note, {"description": "d", **ANY})
        w.manager = McpClientManager(w.dispatcher, FakeRegistry(rows), _settings(), connect=w.computer.connect)
        await w.manager.start()
        managers.append(w.manager)
        w.runner.set_dispatcher(w.dispatcher)
        w.runner._action_gate = gate
        w.plan, w.think = [CLICK], 0.15

        async def script(model, last):
            i = len(model.calls) - 1
            await asyncio.sleep(w.think)  # a picture is taken meanwhile
            if i < len(w.plan):
                async for event in use(w.plan[i], i):
                    yield event
            else:
                yield ev("text_delta", "Done.")
                yield ev("done", stop_reason="end_turn")

        w.model.script = script
        return w

    yield world
    for manager in managers:
        await manager.close()


async def items(w, query="?views=1"):
    r = await _send(w.app, "GET", "/conversation/messages" + query, headers=HEADERS)
    return r.json()["messages"][-1]["steps"]["items"]


async def ask(w):
    await w.say("Look")
    await w.settled()
    return await items(w)


@pytest.mark.parametrize(
    "images, kind, what", [(True, "computer", "the computer"), (False, "service", "desk")]
)
async def test_the_live_and_finished_labels_follow_the_picture_decision_even_without_views(make, images, kind, what):
    w = await make(images=images)
    w.computer.click = asyncio.Event()
    await w.say("Look")
    try:
        await until(lambda: w.computer.calls)
        [live] = await items(w, "")
        assert (live["kind"], live["label"]) == (kind, f"Using {what}")
        assert "views" not in live
    finally:
        w.computer.click.set()
        await w.settled()
    [done] = await items(w, "")
    assert (done["kind"], done["label"]) == (kind, f"Used {what}")


async def test_after_a_call_without_a_picture_the_server_asks_once_and_nobody_else_hears_of_it(make):
    w = await make()
    dispatched, opened, noted = [], [], MagicMock()
    dispatch, open_row = w.dispatcher.dispatch, w.runner._open_for_call

    async def seen_dispatch(name, *args, **kw):
        dispatched.append(name)
        return await dispatch(name, *args, **kw)

    async def seen_row(ctx, name, *args):
        opened.append(name)
        return await open_row(ctx, name, *args)

    w.dispatcher.dispatch, w.runner._open_for_call, w.runner._note_tool_call = seen_dispatch, seen_row, noted
    w.runner._tool_call_recorder = MagicMock()
    [step] = await ask(w)
    assert w.computer.names == ["Click", "Screenshot"]
    [view] = step["views"]
    assert view == {"run": view["run"], "count": 1, "source": "computer", "width": 320, "height": 200}
    assert view["run"].startswith("screen-")
    # The turn, the ledger, the tool-call record and the model know of the click only.
    assert dispatched == opened == [CLICK]
    assert [c.kwargs["name"] for c in noted.call_args_list] == [CLICK]
    sent = json.dumps(w.model.payloads)
    assert '"image"' not in sent and view["run"] not in sent and '"tool_use", "id": "t0"' in sent
    assert all("Screenshot" not in json.dumps(p["messages"]) for p in w.model.payloads)
    assert "views" not in (await items(w, ""))[0]
    r = await _send(w.app, "GET", f"/conversation/views/{view['run']}/1", headers=HEADERS)
    assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).format == "JPEG"
    assert (await _send(w.app, "GET", f"/conversation/views/{view['run']}/1")).status_code == 403
    assert not (w.chat.files.root.parent / "workspace").exists()
    if os.name == "posix":
        assert {p.stat().st_mode & 0o777 for p in (w.folder, w.folder / view["run"])} == {0o700}
    assert (await _send(w.app, "GET", f"/conversation/views/{view['run']}/2", headers=HEADERS)).status_code == 404


async def test_a_picture_that_a_result_brings_is_kept_and_none_is_asked_for(make):
    w = await make()
    w.computer.with_picture = True
    w.plan = [CLICK, LOOK]
    [step] = await ask(w)
    assert w.computer.names == ["Click", "Screenshot"]  # both are calls of Nous
    assert step["count"] == 2 and [v["count"] for v in step["views"]] == [2]


async def test_a_call_of_nous_goes_first_and_the_picture_is_made_up_for(make):
    w = await make()
    w.computer.slow = asyncio.Event()  # the first picture hangs
    w.plan = [CLICK, CLICK]
    clicked = []
    original = w.computer.call_tool

    async def call_tool(name, arguments):
        if name == "Click":
            clicked.append(w.computer.running)  # what still ran as it came
            if len(clicked) == 2:
                w.computer.slow = None
        return await original(name, arguments)

    w.computer.call_tool = call_tool
    [step] = await ask(w)
    assert w.computer.names == ["Click", "Screenshot", "Click", "Screenshot"]
    assert step["views"][0]["count"] == 1 and w.computer.opened == 1


async def test_none_is_asked_for_while_a_call_runs(make):
    w = await make()
    server = w.manager._servers["desk"]
    server.begin_call()  # another turn uses the computer
    try:
        await ask(w)  # waits for the reply to finish with the other call still open
        assert w.computer.names == ["Click"]
    finally:
        server.end_call()
    assert w.computer.together == 1


async def test_a_picture_that_takes_too_long_costs_the_turn_nothing(make, monkeypatch):
    monkeypatch.setattr("nous.mcp_client.manager.ASK_SECONDS", 0.05)
    w = await make()
    w.computer.slow = asyncio.Event()
    w.plan = [CLICK, CLICK, CLICK]
    [step] = await ask(w)
    # One try, then a pause: the server can still be busy with it. The connection stays.
    assert w.computer.names.count("Screenshot") == 1 and w.computer.opened == 1
    assert step["count"] == 3 and step["state"] == "done" and "views" not in step


@pytest.mark.parametrize("pictured", [True, False])
async def test_after_an_element_is_lost_no_more_pictures_are_asked_for(make, pictured):
    w = await make()
    w.plan = [CLICK, CLICK, CLICK]
    w.computer.with_picture = not pictured
    original = w.computer.call_tool

    async def call_tool(name, arguments):
        answer = await original(name, arguments)
        w.computer.with_picture = False
        if name == "Click" and w.computer.names.count("Click") == 2:
            text = "Error: Failed to find element with label 7: out of range"
            return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)
        return answer

    w.computer.call_tool = call_tool
    await ask(w)
    # Without a picture of the server's own before it, the failure is not the picture's doing.
    expected = "Click Screenshot Click Click" if pictured else "Click Click Screenshot Click Screenshot"
    assert w.computer.names == expected.split()


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "not writable"])
async def test_without_the_volume_there_are_no_pictures_and_one_warning(make, caplog, missing):
    w = await make()
    w.plan = [CLICK, CLICK, CLICK]
    if missing:
        w.chat.files.root.rmdir()
    else:
        w.folder.touch()  # no folder can be made there
    [step] = await ask(w)
    assert step["state"] == "done" and step["count"] == 3 and "views" not in step
    assert w.computer.names == ["Click", "Screenshot", "Click", "Click"]
    assert len([r for r in caplog.records if r.name == chat_screens.__name__ and r.levelname == "WARNING"]) == 1
    assert w.chat.files.root.exists() is not missing


async def test_a_call_ends_the_pictures_of_every_reply(make):
    w = await make()
    w.computer.slow = asyncio.Event()
    server = w.manager._servers["desk"]
    await w.dispatcher.dispatch(CLICK, {})  # opens the connection
    both = [asyncio.create_task(w.manager._screenshot(server, lambda tool: True)) for _ in range(2)]
    while w.computer.names.count("Screenshot") < 2:
        await asyncio.sleep(0.01)
    server.begin_call()
    ended = await asyncio.gather(*both, return_exceptions=True)
    assert [type(e) for e in ended] == [chat_screens.GaveWay] * 2 and not server.pictures


async def test_a_picture_that_fails_ends_no_connection(make):
    w = await make()
    w.computer.look_error = ServerErrorReply(-32000)
    w.plan = [CLICK, CLICK]
    [step] = await ask(w)
    assert step["state"] == "done" and w.computer.opened == 1 and "views" not in step


@pytest.mark.parametrize(
    "how", [{"images": False}, {"look": "deny"}, {"gate": MagicMock()}], ids=["images off", "not allowed", "gate on"]
)
async def test_no_picture_is_asked_for_without_the_owners_switches(make, how):
    w = await make(**how)
    if "gate" in how:
        w.runner._action_gate = SimpleNamespace(check=_approve)
    [step] = await ask(w)
    assert w.computer.names == ["Click"] and "views" not in step


async def _approve(*_args, **_kw):
    return SimpleNamespace(approved=True, reason="x", suggestion=None)


async def test_no_picture_is_asked_for_with_a_tool_this_turn_was_not_offered(make):
    w = await make()
    offered = w.runner._offered_tools
    w.runner._offered_tools = lambda *a, **kw: [t for t in offered(*a, **kw) if t["name"] != LOOK]
    [step] = await ask(w)
    assert w.computer.names == ["Click"] and "views" not in step


async def test_only_a_reply_in_the_app_has_pictures(make):
    w = await make()
    await w.telegram("Look", "s1")
    assert w.computer.names == ["Click"] and not w.folder.exists()
    await w.dispatcher.dispatch(CLICK, {})  # any other turn
    assert w.computer.names == ["Click", "Click"] and not w.folder.exists()


async def test_another_tool_between_starts_a_new_row(make):
    w = await make()
    w.plan = [CLICK, CLICK, "list_decisions", CLICK]
    first, memory, last = await ask(w)
    assert first["count"] == 2 and [v["count"] for v in first["views"]] == [2]
    assert "views" not in memory
    assert last["views"][0]["count"] == 1 and last["views"][0]["run"] != first["views"][0]["run"]
    assert {p.name: len(list(p.iterdir())) for p in w.folder.iterdir()} == {
        first["views"][0]["run"]: 2, last["views"][0]["run"]: 1,
    }


def _event(kind, name="", error=False):
    return SimpleNamespace(type=kind, tool_name=name, is_error=error, failure=None)


def test_the_row_moves_on_with_the_steps_of_the_computer():
    steps = Steps()
    steps.take(_event("tool_run", CLICK), None)
    run = steps.computer(None)
    assert steps.snapshot()["items"][-1]["views"] == [{"run": run, "count": 0, "source": "computer"}]
    steps.take(_event("tool_end", CLICK, error=True), None)
    assert steps.view(run, 1)  # the picture comes after its step
    steps.take(_event("tool_run", CLICK), None)
    assert steps.computer(run) == run and steps.view(run, 2)
    assert [item.get("views") for item in steps.snapshot()["items"]] == [
        None, [{"run": run, "count": 2, "source": "computer"}],
    ]
    steps.take(_event("tool_end", CLICK), None)
    steps.take(_event("tool_run", "browser_task"), None)
    steps.take(_event("tool_end", "browser_task"), None)
    steps.take(_event("tool_run", CLICK), None)
    empty = steps.computer(run)
    assert empty != run
    steps.finish(broken_off=False)
    assert "views" not in steps.snapshot()["items"][-1]  # a row that never got a picture


@pytest.fixture
def keeper(tmp_path):
    seen = []
    live = [True]
    screens = Screens(tmp_path / "screens", lambda run: run or chat_screens.new_run(), lambda *v: seen.append(v[:2]),
                      lambda: live[0])
    screens.seen, screens.on = seen, live
    return screens


async def test_two_seconds_lie_between_two_pictures_and_the_last_is_made_up_for(keeper, monkeypatch):
    monkeypatch.setattr(chat_screens, "EVERY_SECONDS", 0.3)
    asked, idle = [], asyncio.Event()
    idle.set()

    async def look():
        asked.append(time.monotonic())
        return drawn(5)

    for _ in range(5):
        keeper.begin("desk")
        keeper.end("desk", [], look, idle)
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.6)
    assert len(asked) == 2 and asked[1] - asked[0] >= 0.29 and [n for _, n in keeper.seen] == [1, 2]
    keeper.begin("desk")
    keeper.on[0] = False  # the reply is over
    keeper.end("desk", [], look, idle)
    await asyncio.sleep(0.35)
    assert len(asked) == 2


async def test_a_lost_connection_is_not_tried_again_in_this_reply(keeper):
    asked, idle = [], asyncio.Event()
    idle.set()

    async def look():
        asked.append(1)
        raise chat_screens.Lost

    for _ in range(3):
        keeper.begin("desk")
        keeper.end("desk", [], look, idle)
        await asyncio.sleep(0.08)
    assert asked == [1]
    assert not keeper._tasks  # nothing waits on


async def test_a_reply_has_sixty_pictures_at_most(keeper):
    keeper.begin("desk")
    for _ in range(chat_screens.PER_REPLY + 5):
        keeper.end("desk", [drawn(9)], None, None)
    while keeper._tasks:
        await asyncio.sleep(0.01)
    [folder] = keeper.root.iterdir()
    assert len(list(folder.iterdir())) == chat_screens.PER_REPLY == keeper.seen[-1][1]


async def test_the_sweep_of_the_attachments_leaves_the_pictures_alone(make):
    w = await make()
    [step] = await ask(w)
    files = w.chat.files
    leftover = files.root / "0f0f0f0f-0f0f-4f0f-8f0f-0f0f0f0f0f0f"
    leftover.touch()
    old = time.time() - 3 * 86_400
    for path in (leftover, w.folder, *w.folder.rglob("*")):
        os.utime(path, (old, old))
    await w.chat.sweep()
    assert not leftover.exists()
    assert (w.folder / step["views"][0]["run"] / "view-001.jpg").is_file()


async def test_the_daily_sweep_deletes_rows_after_seven_days_and_nothing_else(make):
    w = await make()
    [step] = await ask(w)
    run = step["views"][0]["run"]
    day = 86_400
    for name, age in (("screen-0123456789ab", 6), ("screen-ba9876543210", 8), ("0123456789ab", 8), ("notes", 8)):
        (w.folder / name).mkdir()
        os.utime(w.folder / name, (time.time() - age * day,) * 2)
    await w.chat.sweep()
    assert {p.name for p in w.folder.iterdir()} == {run, "screen-0123456789ab", "0123456789ab", "notes"}
    os.utime(w.folder / run, (time.time() - 8 * day,) * 2)
    await w.chat.sweep()
    r = await _send(w.app, "GET", f"/conversation/views/{run}/1", headers=HEADERS)
    assert r.status_code == 410
    sweep(w.folder / "missing")
