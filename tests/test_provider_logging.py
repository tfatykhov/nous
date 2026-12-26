"""Run through the real provider router, with in-process HTTP transports only."""

import asyncio
import json
import logging
from unittest.mock import MagicMock

import httpx
import pytest

from nous.brain import search_models
from nous.llm import openai_compat as compat
from nous.llm import provider_log
from nous.llm.directory import Directory
from nous.llm.jobs import Choice
from nous.llm.router import Router
from tests.test_model_providers import CTX, FIRST, SAMPLE, SECOND, fake, profile, reply, settings  # noqa: F401
from tests.test_model_tools import PAYLOAD, event, mock_server, sse, tool  # noqa: F401
from tests.test_plan_inference import CHAT, LIMIT, PLAN, app, issuer  # noqa: F401


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.INFO)
    return lambda: [(r.levelname, r.getMessage()) for r in caplog.records if r.name == provider_log.__name__]


@pytest.fixture
def client(fake):  # noqa: F811
    directory = Directory(settings(), None)
    directory.publish(1, profile(), {}, {})
    return Router(directory, MagicMock()), fake[1]


async def test_one_line_per_sent_attempt_even_without_recorder(client, lines):
    api, install = client
    refused = httpx.Response(400, json={"error": {"message": "max_tokens: use max_completion_tokens instead"}})
    responses = iter([refused, reply()])
    install(lambda req: next(responses))
    assert (await api.compat.call(SAMPLE, call_context=CTX)).usage == {"input_tokens": 11, "output_tokens": 6}
    (level, failure), (other, success) = lines()
    assert level == "WARNING" and "http=400 Server refused request" in failure
    assert other == "INFO" and "s http=200 in=11 out=6 OK" in success
    assert all("job=episode_summarizer desk/tiny" in line for line in (failure, success))


async def test_failed_validation_and_timeout(client, lines):
    api, install = client
    install(lambda req: reply(""))
    with pytest.raises(compat.ProviderError):
        await api.compat.call(SAMPLE, call_context=CTX)

    def timeout(req):
        raise httpx.ReadTimeout("private transport detail")

    install(timeout)
    with pytest.raises(TimeoutError):
        await api.compat.call(SAMPLE, call_context=CTX)
    (level, invalid), (other, timed) = lines()
    assert level == other == "WARNING"
    assert "http=200 in=11 out=6 Answer did not fit the request" in invalid
    assert timed.endswith("Timed out") and "private" not in timed


async def test_cancelled_stream_is_logged_once(mock_server, lines):  # noqa: F811
    started = asyncio.Event()

    async def hang(req):
        started.set()
        await asyncio.Event().wait()

    api, ctx = mock_server(hang)
    task = asyncio.create_task(anext(api.stream(PAYLOAD, call_context=ctx)))
    await asyncio.wait_for(started.wait(), 3)
    assert not lines()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [(level, text)] = lines()
    assert level == "WARNING" and "job=chat desk/tiny" in text and text.endswith("Cancelled")


async def test_early_stream_close_and_success(mock_server, lines):  # noqa: F811
    api, ctx = mock_server(lambda req: sse(event({"content": "hello"}, "stop")))
    stream = api.stream(PAYLOAD, call_context=ctx)
    await anext(stream)
    assert not lines()
    await stream.aclose()
    assert [ev async for ev in api.stream(PAYLOAD, call_context=ctx)]
    (level, closed), (other, answered) = lines()
    assert level == "WARNING" and closed.endswith("Cancelled")
    assert other == "INFO" and answered.endswith("http=200 OK")  # no estimated counts


async def test_plan_reports_counts_without_response_text(app, lines):  # noqa: F811
    assert [ev async for ev in app.stream({**SAMPLE, "model": PLAN}, call_context=CHAT)]
    [(level, text)] = lines()
    assert level == "INFO" and "job=chat ChatGPT/zeta" in text and "in=9 out=4 OK" in text
    assert "Hi" not in text


async def test_probe_reports_only_one_line_and_retains_false_and_unknown(client, lines):
    api, install = client

    def respond(req):
        data = json.loads(req.content)
        if data.get("stream"):
            return sse(event({"content": "blue"}, "stop"))
        if "tools" in data:
            return httpx.Response(400, json={"error": {"message": "private"}})
        if "response_format" in data:
            return reply('{"has_date":false}')
        return reply("blue")

    install(respond)
    server = api.directory.profile.servers[0]
    result = await compat.probe(server, "tiny", "")
    assert result["seconds"] and result["tools"] is False and result["schema"] and result["images"] and result["stream"]
    [(level, text)] = lines()
    assert level == "INFO" and "Test desk/tiny" in text
    assert "tools=no (Server refused request) form=yes images=yes streaming=yes" in text
    install(lambda req: httpx.Response(503))
    assert all(v is None for v in (await compat.probe(server, "tiny", "")).values())
    assert len(lines()) == 2 and lines()[1][0] == "WARNING" and "no answer (Server error)" in lines()[1][1]


async def test_listing_and_search(client, lines):
    api, install = client
    directory = api.directory
    assert len(await directory.discover("desk")) == 1
    choice = search_models.Choice(server="desk", model="tiny", limit=100)
    install(lambda req: httpx.Response(200, json={"data": [dict(index=i, embedding=[1]) for i in range(2)]}))
    spec = await search_models.probe(choice, directory)
    live = search_models.Compatible(spec, directory)
    await live._vectors(["one", "two"])
    assert lines() == [("INFO", "List models desk count=1")]
    install(lambda req: httpx.Response(503))
    with pytest.raises(compat.ProviderError):
        await directory.discover("desk")
    with pytest.raises(compat.ProviderError):
        await search_models.probe(choice, directory)
    with pytest.raises(compat.ProviderError):
        await live._vectors(["one"])
    assert lines()[1:] == [
        ("WARNING", f"{label} http=503 Server error")
        for label in ("List models desk", "Embedding test desk/tiny", "Embedding desk/tiny")
    ]


async def test_logs_only_safe_fields_even_on_backup(db, client, caplog, lines, monkeypatch):
    api, install = client
    api.directory.db = db
    api.directory.profile.servers[1].address = "https://marker-address.example/v1"
    monkeypatch.setattr(api.directory, "key", lambda server: "marker-key")
    payload = {**SAMPLE, "model": SECOND, "messages": [{"role": "user", "content": "marker-prompt"}]}

    def respond(req):
        assert req.headers["authorization"] == "Bearer marker-key"
        assert b"marker-prompt" in req.content
        if req.url.host == "marker-address.example":
            return httpx.Response(401, headers={"x-private": "marker-header"}, json={"error": "marker-error"})
        return reply("marker-answer")

    install(respond)
    assert (await api.call(payload, call_context=CTX)).content[0]["text"] == "marker-answer"
    await api.directory.drain()
    assert len(lines()) == 3 and f"{SECOND} -> {FIRST}" in lines()[1][1]
    install(lambda req: sse(event({"tool_calls": [tool(0, "paint", '{"color":"marker-tool"}')]}, "tool_calls")))
    assert [ev async for ev in api.stream(PAYLOAD, call_context=CHAT)]
    assert "marker-" not in caplog.text and "192.168.1.4" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records if r.name == provider_log.__name__)


async def test_clean_names_and_broken_logger(client, lines, monkeypatch):
    api, install = client
    server = api.directory.profile.servers[0]
    server.name = "bad\r\n\x00\x1bname"
    await compat.probe(server, "abc\u2028" + "z" * 300, "")
    [(level, text)] = lines()
    assert text.isprintable() and "z" * 101 not in text
    monkeypatch.setattr(provider_log.logger, "log", MagicMock(side_effect=RuntimeError("broken handler")))
    install(lambda req: reply())
    server.name = "desk"
    assert (await api.compat.call(SAMPLE, call_context=CTX)).content[0]["text"] == "done"
    assert (await compat.probe(server, "tiny", ""))["seconds"]


async def test_deadline_is_not_reported_as_caller_cancellation(client, lines):
    api, install = client
    api.directory.profile.choices[CTX.job] = Choice(model=FIRST, timeout=0.1, fallback="stop")
    api.directory.note = MagicMock()

    async def hang(req):
        await asyncio.Event().wait()

    install(hang)
    with pytest.raises(TimeoutError):
        await api.call(SAMPLE, call_context=CTX)
    [(level, text)] = lines()
    assert level == "WARNING" and text.endswith("Timed out")


async def test_plan_refusal_then_local_preflight_rejection(app, lines):  # noqa: F811
    app.events = httpx.Response(429, json={"error": LIMIT})
    for _ in range(2):
        with pytest.raises(compat.ProviderError):
            await app.call({**SAMPLE, "model": PLAN}, call_context=CHAT)
    [(level, text)] = lines()
    assert len(app.requests) == 1 and level == "WARNING" and "http=429 ChatGPT plan limit reached" in text


async def test_probe_timeout_and_unexpected_answer_keep_unknown(client, lines):
    api, install = client

    def respond(req):
        data = json.loads(req.content)
        if "tools" in data:
            raise httpx.ReadTimeout("marker-exception")
        if "stream" in data:
            return sse(event({"content": "blue"}, "stop"))
        return reply("red")

    install(respond)
    results = await compat.probe(api.directory.profile.servers[0], "tiny", "")
    assert results["tools"] is results["schema"] is results["images"] is None
    [(level, text)] = lines()
    assert level == "INFO" and "marker" not in text
    assert "tools=unknown (Timed out) form=unknown (Unexpected answer) images=unknown (Unexpected answer)" in text


@pytest.mark.parametrize("read", [0, 7])
async def test_cached_tokens_logged_separately_with_inclusive_input(client, lines, read):
    api, install = client
    body = reply().json()
    body["usage"]["prompt_tokens_details"] = {"cached_tokens": read}
    install(lambda req: httpx.Response(200, json=body))
    await api.compat.call(SAMPLE, call_context=CTX)
    assert f"in=11 out=6 cached={read} OK" in lines()[0][1]
