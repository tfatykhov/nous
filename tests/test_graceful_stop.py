"""A stop ends open requests 15 seconds in, and the turns it ends still get their last records saved."""

from __future__ import annotations

import asyncio
import gc
import socket
import threading
import time
from types import SimpleNamespace

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import StreamingResponse
from starlette.routing import Route
from test_runner_authorization import _MockBrain, _MockHeart, _settings
from test_runner_background import _MockCognitive

import nous.main as server
from nous.api.anthropic_client import StreamEvent
from nous.api.runner import AgentRunner
from nous.api.tools import ToolDispatcher


def test_a_stop_with_an_open_endless_stream_reaches_the_shutdown(monkeypatch):
    """main() hands uvicorn the limit; with it a stream that never ends does not keep the lifespan from ending."""
    monkeypatch.setattr(server, "GRACEFUL_SHUTDOWN_SECONDS", 0)  # no real seconds
    monkeypatch.setattr(server, "configure_logging", lambda level: None)
    ended: list[bool] = []
    state: dict = {}

    async def endless(request):
        async def chunks():
            while True:
                yield b"data: x\n\n"
                await asyncio.sleep(0.05)

        return StreamingResponse(chunks(), media_type="text/event-stream")

    async def lifespan(app):
        yield
        ended.append(True)

    app = Starlette(routes=[Route("/stream", endless)], lifespan=lifespan)
    monkeypatch.setattr(server, "build_app", lambda settings: app)

    def run(app, **kwargs):
        state["server"] = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=0,
                log_level="warning",
                **{k: v for k, v in kwargs.items() if k == "timeout_graceful_shutdown"},
            )
        )
        state["server"].run()

    monkeypatch.setattr(uvicorn, "run", run)
    thread = threading.Thread(target=server.main, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not (srv := state.get("server")) or not srv.started:
        assert time.monotonic() < deadline, "the server did not start"
        time.sleep(0.01)
    port = srv.servers[0].sockets[0].getsockname()[1]
    with socket.create_connection(("127.0.0.1", port)) as client:
        client.sendall(b"GET /stream HTTP/1.1\r\nHost: x\r\n\r\n")
        seen = b""
        while b"data: x" not in seen:  # the stream is open
            seen += client.recv(4096)
        srv.should_exit = True
        thread.join(10)
        still_open = thread.is_alive()
    srv.force_exit = True  # without the limit this ends the server, and the test fails instead of hanging
    thread.join(10)
    assert not still_open
    assert ended == [True]


class _SlowPostTurn(_MockCognitive):
    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self.events = events

    async def post_turn(self, *args, **kwargs):
        await asyncio.sleep(0.2)
        self.events.append("post_turn")
        return await super().post_turn(*args, **kwargs)


def _runner(events: list[str]) -> AgentRunner:
    runner = AgentRunner(_SlowPostTurn(events), _MockBrain(), _MockHeart(), _settings())
    runner.set_dispatcher(ToolDispatcher())
    runner._api_shared = True
    return runner


async def _answers(*args, **kwargs):
    yield StreamEvent(type="text_delta", text="hello")
    yield StreamEvent(type="done", stop_reason="end_turn")


async def test_a_turn_that_ended_leaves_nothing_a_stop_would_wait_for():
    runner = _runner([])
    runner._call_api_stream = _answers
    async for _ in runner.stream_chat("s1", "go"):
        pass
    assert not list(runner._turns_pending) and not runner._ledger_pending_tasks


async def test_a_turn_whose_end_fails_leaves_nothing_a_stop_would_wait_for(monkeypatch):
    runner = _runner([])
    runner._call_api_stream = _answers

    def broken(*args, **kwargs):
        raise RuntimeError("no memory")

    monkeypatch.setattr(runner, "_remember_reply", broken)
    with pytest.raises(RuntimeError):
        async for _ in runner.stream_chat("s1", "go"):
            pass
    gc.collect()
    assert not list(runner._turns_pending)


async def test_a_cut_turn_has_its_turn_row_and_its_post_turn_before_the_database_closes():
    events: list[str] = []
    recorder = SimpleNamespace(record=lambda rec: None, record_turn=lambda rec: events.append("turn row"))
    runner = AgentRunner(_SlowPostTurn(events), _MockBrain(), _MockHeart(), _settings(tool_call_log_enabled=True))
    runner.set_dispatcher(ToolDispatcher())
    runner.set_tool_call_recorder(recorder)
    runner._api_shared = True
    started = asyncio.Event()

    async def hangs(*args, **kwargs):
        yield StreamEvent(type="text_delta", text="partial")
        started.set()
        await asyncio.Event().wait()

    runner._call_api_stream = hangs

    async def drive():
        async for _ in runner.stream_chat("s1", "go"):
            pass

    async def disconnect():
        events.append("database closed")

    request = asyncio.create_task(drive())
    await started.wait()
    request.cancel()  # what uvicorn does to its request tasks, then it goes on to the shutdown without waiting
    await server.shutdown_components({"runner": runner, "database": SimpleNamespace(disconnect=disconnect)})
    assert events == ["turn row", "post_turn", "database closed"]
