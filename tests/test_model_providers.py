"""Synthetic servers. No external model traffic, even on failure."""

import asyncio
import base64
import hashlib
import json
import os
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from starlette.applications import Starlette

from nous.api.anthropic_client import create_client
from nous.api.model_routes import model_routes
from nous.api.owner_guard import OwnerGuard
from nous.api.preamble import CLAUDE_CODE_PREAMBLE
from nous.config import Settings
from nous.goals.cost import prices
from nous.handlers import call_background_llm, call_background_llm_structured
from nous.llm import openai_compat as compat
from nous.llm.directory import Conflict, Directory
from nous.llm.jobs import JOBS, Choice, Model, Profile, Server
from nous.llm.router import Router
from nous.observability.model_calls import PURPOSES, CallContext, model_call_context

FIRST = "desk/tiny"
SECOND = "spare/lab/other"
SAMPLE = {
    "model": FIRST,
    "max_tokens": 100,
    "system": [
        {"type": "text", "text": CLAUDE_CODE_PREAMBLE},
        {"type": "text", "text": "Sort words", "cache_control": {}},
    ],
    "messages": [{"role": "user", "content": "Blue"}],
    "thinking": {"type": "adaptive"},
    "output_config": {"effort": "high"},
}
CTX = CallContext(purpose="episode_summarizer")
SCHEMA = {"type": "object", "properties": {"color": {"type": "string"}}, "required": ["color"]}
USER_SECRET = "invented-owner"


def settings(**kw):
    return Settings(
        _env_file=None,
        ANTHROPIC_API_KEY="",
        ANTHROPIC_AUTH_TOKEN="",
        OPENAI_API_KEY="",
        agent_id="test-model-" + uuid4().hex[:10],
        owner_route_secret_sha256=hashlib.sha256(USER_SECRET.encode()).hexdigest(),
        **kw,
    )


def profile():
    return Profile(
        default=FIRST,
        servers=[
            Server(name="desk", address="http://192.168.1.4:8000/v1", free=True),
            Server(name="spare", address="http://10.4.0.3:8000/v1"),
        ],
        models=[Model(server="desk", name="tiny", output=64), Model(server="spare", name="lab/other")],
    )


def test_all_purposes_known():
    assert set(JOBS) - {"goal_review", "team_lead"} | {
        "browser_task", "embedding", "rerank", "unlabelled", "dream_night", "dream_picker", "wide_picker",
        "shelf_life", "later_news", "night_question",
    } == PURPOSES


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.org",
        "http://169.254.169.254",
        "http://127.0.0.1",
        "https://user:secret@example.org",
        "https://example.org/?key=x",
        "http://localhost",
        "https://[fe80::1]",
    ],
)
def test_reject_address(url):
    with pytest.raises(ValueError):
        Server(name="bad", address=url)


@pytest.mark.parametrize("block", ["image", "document", "tool_use", "tool_result"])
def test_refuse_before_transport(block):
    with pytest.raises(compat.ProviderError):
        compat.translate({**SAMPLE, "messages": [{"role": "user", "content": [{"type": block}]}]}, "tiny", 64)
    with pytest.raises(compat.ProviderError):
        compat.translate({**SAMPLE, "tools": [{}, {}]}, "tiny", 64)


def reply(body="done", stop="stop"):
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": stop, "message": {"content": body}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 6},
        },
    )


def test_schema_validation_and_cutoff():
    data, tool = compat.translate({**SAMPLE, "tools": [{"name": "choose", "input_schema": SCHEMA}]}, "tiny", 64)
    assert data["response_format"]["json_schema"]["schema"] == SCHEMA
    with pytest.raises(compat.ProviderError):
        compat.parse(reply("{}").json(), data, tool)
    partial = compat.parse(reply('{"color":', "length").json(), data, tool)
    assert partial.stop_reason == "max_tokens" and partial.content[0]["type"] == "text"
    assert partial.usage == {"input_tokens": 11, "output_tokens": 6}
    fmt = {"format": {"type": "json_schema", "schema": SCHEMA}}
    data, tool = compat.translate({**SAMPLE, "output_config": fmt}, "tiny", 64)
    assert compat.parse(reply('{"color":"red"}').json(), data, tool).content[0]["type"] == "text"


@pytest.fixture
def fake(monkeypatch):
    calls = []

    async def respond(req):
        calls.append(req)
        if req.method == "GET":
            return httpx.Response(
                200, json={"data": [{"id": "tiny", "context_length": 8192, "pricing": {"prompt": "0.000001"}}]}
            )
        data = json.loads(req.content)
        if "tools" in data:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"tool_calls": [{"function": {"name": "choose", "arguments": '{"color":"blue"}'}}]}}
                    ]
                },
            )
        if data.get("response_format", {}).get("json_schema", {}).get("name") == "date_window":
            return reply('{"has_date":false}')
        return reply('{"color":"blue"}' if "response_format" in data else "blue")

    def install(handler):
        monkeypatch.setattr(
            compat, "guarded_client", lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )

    install(respond)
    return calls, install


async def test_off_passes_payload_and_context_without_copy_or_extra_calls():
    d = Directory(settings(), None)
    d.claude = True
    client = MagicMock(call=AsyncMock(), close=AsyncMock(), start=AsyncMock())
    api = Router(d, client)
    data = {**SAMPLE, "model": "claude-x"}
    before = json.dumps(data)
    await api.start()
    result = await api.call(data, call_context=CTX)
    assert result is client.call.return_value and json.dumps(data) == before
    assert client.call.await_args.args[0] is data and client.call.await_args.kwargs["call_context"] is CTX
    assert not d.events
    await api.close()
    client.close.assert_awaited_once()


@pytest.mark.postgres_only
async def test_write_only_owner_choices_and_live_reload(db, tmp_path, fake, caplog):
    calls, _ = fake
    path = tmp_path / "key"
    path.write_bytes(base64.b64encode(os.urandom(32)))
    s = settings(mcp_client_key_file=str(path))
    d = Directory(s, db)
    await d.load()
    api = create_client(s)
    await api.start()
    app = Starlette(routes=model_routes(s, OwnerGuard(s)))
    secret = "invented-bearer-value"
    p = profile()
    p.choices["action_gate"] = Choice(model=SECOND, timeout=12)
    payload = {"revision": 0, "profile": p.model_dump(), "keys": {"desk": secret}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        url = "/settings/models"
        assert (await c.put(url, json=payload)).status_code == 403
        assert (await c.get(url)).status_code == 403
        assert (await c.post(url + "/desk/discover")).status_code == 403
        c.headers["X-Nous-Owner-Secret"] = USER_SECRET
        res = await c.put(url, json=payload)
        assert res.status_code == 200, res.text
        assert res.json()["probes"][FIRST]["schema"] and res.json()["probes"][FIRST]["tools"]
        assert secret not in res.text and secret not in (await c.get(url)).text
        assert (await c.put(url, json=payload)).status_code == 409
        offered = (await c.post(url + "/desk/discover")).json()["models"][0]
        assert offered["input_price"] == 1 and offered["output_price"] is None and offered["context"] == 8192
        assert all(("authorization" in req.headers) == (req.url.host == "192.168.1.4") for req in calls)
        assert s.action_gating_timeout_seconds == 12
        assert prices(s)[FIRST]["input"] == 0 and SECOND not in prices(s)
        await api.call(SAMPLE, call_context=CTX)
        data = json.loads(calls[-1].content)
        assert data == {
            "model": "tiny",
            "messages": [{"role": "system", "content": "Sort words"}, {"role": "user", "content": "Blue"}],
            "max_tokens": 64,  # the model's own limit wins over the room for thinking
        }
        assert await call_background_llm_structured(
            api, FIRST, "Choose", "Blue", "choose", "Pick", SCHEMA, purpose="fact_dedup"
        ) == {"color": "blue"}
        with model_call_context(purpose="action_gate"):
            await api.call({**SAMPLE, "model": SECOND})
        assert json.loads(calls[-1].content)["model"] == "lab/other"
        assert "authorization" not in calls[-1].headers
        async with db.session() as session:
            stored = (
                await session.execute(
                    text("select credentials from nous_system.model_providers where agent_id=:a"), {"a": s.agent_id}
                )
            ).scalar()
        assert secret not in str(stored) and secret not in caplog.text
        reloaded = Directory(s, db)
        await reloaded.load()
        assert reloaded.key(p.servers[0]) == secret
        p.servers[0].address = "http://10.0.0.3/v1"
        await d.save(1, p, {})
        assert not d.key(p.servers[0])
    await api.close()


@pytest.mark.postgres_only
@pytest.mark.parametrize("purpose", ["dream_night", "wide_picker"])
async def test_dream_call_never_retries_or_falls_back(db, fake, purpose):
    _, install = fake
    seen = []

    async def handler(req):
        seen.append(req.url.host)
        return httpx.Response(400, json={"error": {"param": "reasoning_effort"}})

    install(handler)
    d = Directory(settings(), db)
    await d.load()
    await d.save(0, profile(), {}, test_new=False)
    client = create_client(d.settings)
    try:
        with pytest.raises(compat.ProviderError):
            await client.call({**SAMPLE, "model": SECOND}, call_context=CallContext(purpose=purpose))
        assert seen == ["10.4.0.3"]
    finally:
        await client.close()


@pytest.mark.postgres_only
async def test_stop_and_fallback_counts_and_no_redirect(db, fake):
    _, install = fake
    seen = []

    async def handler(req):
        seen.append(req.url.host)
        if req.url.host == "10.4.0.3":
            return httpx.Response(307, headers={"Location": "https://elsewhere.example/"})
        return reply()

    install(handler)
    d = Directory(settings(), db)
    await d.load()
    p = profile()
    p.choices["episode_summarizer"] = Choice(model=SECOND, local_only=True)
    await d.save(0, p, {}, test_new=False)
    client = create_client(d.settings)
    assert await call_background_llm(client, FIRST, "x", "y", purpose=CTX.purpose) == "done"
    assert seen == ["10.4.0.3", "192.168.1.4"]
    assert (await d.summary())["events"][0]["fallback"] == FIRST
    p = p.model_copy(deep=True)
    p.choices["episode_summarizer"].fallback = "stop"
    p.choices["action_gate"] = Choice(model=SECOND, timeout=0.1, fallback="stop")
    await d.save(1, p, {}, test_new=False)
    with pytest.raises(compat.ProviderError):
        await client.call({**SAMPLE, "model": SECOND}, call_context=CTX)
    assert len(seen) == 3

    async def slow(req):
        await asyncio.sleep(5)

    install(slow)
    with pytest.raises(TimeoutError):
        await client.call({**SAMPLE, "model": SECOND}, call_context=CallContext(purpose="action_gate"))
    assert any(j["counts"].get("timeouts") == 1 for j in (await d.summary())["jobs"])
    p = p.model_copy(deep=True)
    p.servers[1].enabled = False
    with pytest.raises(Conflict):
        await d.save(2, p, {})
    await client.close()


@pytest.fixture
async def fresh_database():
    from pathlib import Path

    import asyncpg

    name = "nous_fresh_" + uuid4().hex[:12]
    defaults = settings()
    server = await asyncpg.connect(
        user=defaults.db_user,
        password=defaults.db_password,
        host=defaults.db_host,
        port=defaults.db_port,
        database=defaults.db_name,
    )
    try:
        await server.execute(f'CREATE DATABASE "{name}"')
    except asyncpg.InsufficientPrivilegeError:
        await server.close()
        pytest.skip("the application role may not create a database")
    try:
        conn = await asyncpg.connect(
            user=defaults.db_user,
            password=defaults.db_password,
            host=defaults.db_host,
            port=defaults.db_port,
            database=name,
        )
        try:
            for script in ("init.sql", "seed.sql"):
                await conn.execute((Path(__file__).parents[1] / "sql" / script).read_text())
        finally:
            await conn.close()
        yield name
    finally:
        await server.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        await server.close()


@pytest.mark.postgres_only
async def test_boot_without_paid_keys(fresh_database, monkeypatch, tmp_path, fake):
    from pathlib import Path

    from nous import main

    monkeypatch.setenv("DB_NAME", fresh_database)
    monkeypatch.setenv("NOUS_MODEL_SERVER_URL", "http://192.168.1.4:8000/v1")
    monkeypatch.delenv("NOUS_MODEL_SERVER_NAME", raising=False)
    monkeypatch.setenv("NOUS_MODEL_SERVER_MODEL", "tiny")
    monkeypatch.setenv("NOUS_MODEL_SERVER_KEY", "")
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "BRAVE_SEARCH_API_KEY"):
        monkeypatch.setenv(key, "")
    s = Settings(_env_file=Path(__file__).parents[1] / ".env.example", workspace_dir=str(tmp_path))
    assert s.db_name == fresh_database
    send = httpx.AsyncClient.send
    external = []

    async def isolated(self, req, *args, **kwargs):
        if req.url.host != "192.168.1.4" or not isinstance(self._transport, httpx.MockTransport):
            external.append(req.url.host)
            raise AssertionError("unexpected external request")
        return await send(self, req, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", isolated)
    components = await main.create_components(s)
    try:
        assert not components["embedding_provider"]
        api = components["api_client"]
        assert isinstance(api, Router) and not api.started
        assert s.model == "home/tiny"
        assert (await api.directory.summary())["textOnly"]
        assert (
            await call_background_llm(api, s.background_model, "Sort", "Blue", purpose="episode_summarizer") == "blue"
        )
        from nous.events import Event

        _, install = fake
        learned = "The invented telescope uses a cerulean viewfinder."
        turns = []

        def local(request):
            body = json.loads(request.content)
            if body.get("stream"):
                turns.append(body)
                if len(turns) == 1:
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "type": "function",
                                "function": {
                                    "name": "learn_fact",
                                    "arguments": json.dumps({"content": learned, "category": "technical"}),
                                },
                            }
                        ]
                    }
                    reason = "tool_calls"
                else:
                    delta, reason = {"content": "Stored."}, "stop"
                chunk = {"choices": [{"delta": delta, "finish_reason": reason}]}
                return httpx.Response(200, text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")
            return reply("blue")

        install(local)
        runner = components["runner"]
        events = [e async for e in runner.stream_chat("offline", "Remember this technical fact. " + learned)]
        assert len(turns) == 2, [(e.type, e.text[:100]) for e in events]
        assert any(e.type == "tool_end" and not e.is_error for e in events)
        assert turns[1]["messages"][-1]["role"] == "tool"
        assert any(learned in row.content for row in await components["heart"].search_facts("cerulean"))
        assert await runner.end_conversation("offline")
        sleeper = components["sleep_handler"]
        emit = AsyncMock(wraps=sleeper._bus.emit)
        monkeypatch.setattr(sleeper._bus, "emit", emit)
        await sleeper.handle(Event(type="sleep_started", agent_id=s.agent_id, data={}))
        await sleeper._sleep_task
        assert not sleeper._sleeping
        completed = next(c.args[0] for c in emit.await_args_list if c.args[0].type == "sleep_completed")
        assert completed.data["phases_completed"] and not completed.data["interrupted"]
        monkeypatch.setenv("NOUS_MODEL_SERVER_MODEL", "different")
        loaded = Directory(s, api.directory.db)
        await loaded.load()
        assert (await loaded.summary())["ignored"] and loaded.selected("chat") == "home/tiny"
    finally:
        await main.shutdown_components(components)
    assert not external


@pytest.mark.postgres_only
async def test_record_attempts_against_real_model_and_never_save_server_errors(db, fake, caplog):
    from test_model_call_recorder import _attempts, _recorder, _rows

    _, install = fake
    secret = "an-invented-test-value"

    async def attempt(req):
        if req.url.host == "10.4.0.3":
            assert req.headers["authorization"] == "Bearer " + secret
            return httpx.Response(401, json={"error": secret})
        assert "authorization" not in req.headers
        return reply()

    install(attempt)
    d = Directory(settings(), db)
    await d.load()
    p = profile()
    d.seed.name = "spare"
    d.seed.url = p.servers[1].address
    from pydantic import SecretStr

    d.seed.key = SecretStr(secret)
    d.publish(1, p, {"spare": ["environment"]}, {})
    writer, recorder = _recorder(db, d.agent)
    client = create_client(d.settings, recorder)
    await client.call({**SAMPLE, "model": SECOND}, call_context=CTX)
    await client.close()
    await writer.drain(5)
    rows = await _rows(db, d.agent)
    assert len(rows) == 2
    assert {r["purpose"] for r in rows} == {CTX.purpose}
    assert len({r["group_id"] for r in rows}) == 1 and rows[0]["group_id"]
    failed, real = sorted(rows, key=lambda r: r["is_fallback"])
    assert (failed["model"], failed["status"]) == (SECOND, "error")
    assert (real["model"], real["status"], real["output_tokens"]) == (FIRST, "ok", 6)
    attempts = await _attempts(db, failed["id"])
    assert len(attempts) == 1 and attempts[0]["http_status"] == 401
    assert secret not in str((rows, attempts, await d.summary(), caplog.text))


@pytest.mark.postgres_only
async def test_local_only_and_slower_than_check_limit(db, fake):
    calls, _ = fake
    d = Directory(settings(), db)
    await d.load()
    p = profile()
    p.servers[1].address = "https://api.example.com/v1"
    p.choices["action_gate"] = Choice(model=FIRST, local_only=True, timeout=5)
    p.default = SECOND
    assert d.fallback("action_gate", FIRST, p) is None
    p.choices["action_gate"].fallback = SECOND
    with pytest.raises(Conflict):
        await d.save(0, p, {})
    p.choices["action_gate"].local_only = False
    with pytest.raises(Conflict):
        await d.validate(p, {FIRST: {"seconds": 4}, SECOND: {"seconds": 2}})
    assert not calls
    p.choices["action_gate"] = Choice(model=FIRST, local_only=True)
    await d.save(0, p, {}, test_new=False)
    with pytest.raises(compat.ProviderError):
        await create_client(d.settings).call(
            {**SAMPLE, "model": SECOND}, call_context=CallContext(purpose="action_gate")
        )
    assert not calls


async def test_provider_cannot_echo_a_key_into_answers_or_error_text(fake):
    _, install = fake
    key = "invented-credential"
    install(lambda req: reply(key))
    with pytest.raises(compat.ProviderError) as failure:
        await compat.request("https://example.com/v1", key, "/models")
    assert key not in str(failure.value)


async def test_unsupported_payload_cannot_reach_fallback_or_browser(fake):
    from nous.browser.loop import _auth_headers

    calls, _ = fake
    config = settings()
    d = Directory(config, None)
    d.claude = True
    config._model_providers = d
    p = profile()
    p.claude = False
    p.choices["episode_summarizer"] = Choice(model=FIRST, fallback=SECOND)
    d.publish(1, p, {}, {})
    d.note = MagicMock()
    with pytest.raises(compat.Unsupported):
        await create_client(config).call({**SAMPLE, "tools": [{}, {}]}, call_context=CTX)
    assert not calls
    assert d.note.call_args.args[2] is None
    with pytest.raises(ValueError, match="enabled Claude"):
        _auth_headers(config)


@pytest.mark.parametrize("budget", [1, 2])
async def test_schema_failure_uses_one_shared_request_budget(fake, budget):
    _, install = fake
    sent = []

    async def handler(req):
        sent.append(req.url.host)
        return reply('{"color":"blue"}' if req.url.host == "10.4.0.3" else "{}")

    install(handler)
    d = Directory(settings(), None)
    p = profile()
    p.choices["outside_judge"] = Choice(model=FIRST, fallback=SECOND)
    d.publish(1, p, {}, {})
    d.note = MagicMock()
    usage = {}
    answer = await call_background_llm_structured(
        Router(d, None),
        FIRST,
        "pick",
        "blue",
        "select",
        "pick one",
        SCHEMA,
        purpose="outside_judge",
        usage_out=usage,
        max_requests=budget,
    )
    assert sent == ["192.168.1.4", "10.4.0.3"][:budget]
    assert usage["requests"] == budget
    assert answer == ({"color": "blue"} if budget == 2 else None)
    assert d.note.call_args.args[2] == (SECOND if budget == 2 else None)


@pytest.mark.parametrize("can", [True, False])
def test_the_router_defers_tools_as_its_claude_client_does(can):
    assert Router(Directory(settings(), None), MagicMock(supports_deferred_tools=can)).supports_deferred_tools is can
    assert Router(Directory(settings(), None), object()).supports_deferred_tools is False


@pytest.mark.parametrize("budget", [1, 2])
async def test_a_wrapped_client_shares_the_budget_and_sees_the_reply(fake, budget):
    from nous.judge.brief_judge import _LastReply

    _, install = fake
    sent = []

    async def handler(req):
        sent.append(req.url.host)
        return reply('{"color":"blue"}' if req.url.host == "10.4.0.3" else "{}")

    install(handler)
    d = Directory(settings(), None)
    p = profile()
    p.choices["brief_judge"] = Choice(model=FIRST, fallback=SECOND)
    d.publish(1, p, {}, {})
    d.note = MagicMock()
    kept, usage = _LastReply(Router(d, None)), {}
    answer = await call_background_llm_structured(
        kept,
        "claude-old",
        "pick",
        "blue",
        "select",
        "pick one",
        SCHEMA,
        purpose="brief_judge",
        usage_out=usage,
        max_requests=budget,
    )
    assert sent == ["192.168.1.4", "10.4.0.3"][:budget]
    assert usage["requests"] == budget
    assert answer == ({"color": "blue"} if budget == 2 else None)
    assert (kept.reply is not None) is (budget == 2)


async def test_the_outside_judge_records_the_model_that_answered(fake, monkeypatch):
    from nous.judge import model_judge

    _, install = fake

    async def handler(req):
        return httpx.Response(500) if req.url.host == "192.168.1.4" else reply("{}")

    install(handler)
    d = Directory(settings(), None)
    p = profile()
    p.choices["outside_judge"] = Choice(model=FIRST, fallback=SECOND)
    d.publish(1, p, {}, {})
    d.note = MagicMock()
    monkeypatch.setattr(model_judge, "render_record", lambda record: "record")
    out = await model_judge.BackgroundModelJudge(Router(d, None), "claude-old").grade(
        MagicMock(subject_id="1"), timeout=5
    )
    assert out.model == SECOND


async def test_a_home_job_stays_home_when_the_fallback_moves_during_the_first_call(fake):
    _, install = fake
    sent = []
    d = Directory(settings(), None)
    p = profile()
    p.choices["episode_summarizer"] = Choice(model=FIRST, fallback=SECOND, local_only=True)
    d.publish(1, p, {}, {})
    d.note = MagicMock()

    async def handler(req):
        sent.append(req.url.host)
        moved = p.model_copy(deep=True)
        moved.servers[1].address = "https://models.example.com/v1"
        d.publish(2, moved, {}, {})
        return httpx.Response(500)

    install(handler)
    with pytest.raises(compat.ProviderError, match="home network"):
        await Router(d, None).call(SAMPLE, call_context=CTX)
    with pytest.raises(compat.ProviderError, match="home network"):
        await compat.OpenAICompatible(d).call({**SAMPLE, "model": SECOND}, call_context=CTX)
    assert sent == ["192.168.1.4"]


def test_room_for_thinking_and_its_tokens_are_counted():
    data, tool = compat.translate({**SAMPLE, "max_tokens": 64}, "tiny", None)
    assert data["max_tokens"] == compat.LEAST_OUTPUT
    assert compat.translate({**SAMPLE, "max_tokens": 9000}, "tiny", None)[0]["max_tokens"] == 9000
    answer = reply().json()
    answer["usage"]["total_tokens"] = 100  # 11 in, 6 of the answer, 83 of thinking
    assert compat.parse(answer, data, tool).usage == {"input_tokens": 11, "output_tokens": 89}
    answer["usage"]["total_tokens"] = 0
    assert compat.parse(answer, data, tool).usage == {"input_tokens": 11, "output_tokens": 6}


async def test_a_refused_form_is_sent_once_more_without_list_limits(fake):
    _, install = fake
    sent = []

    async def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(400, json={"error": {"message": "too many states"}})

    install(handler)
    items = {
        "type": "array",
        "maxItems": 2,
        "items": {"type": "object", "properties": {"maxItems": {"type": "string"}}},
    }
    form = {"response_format": {"json_schema": {"schema": items}}}
    with pytest.raises(compat.ProviderError):
        await compat.complete("https://example.org/v1", "", form)
    assert len(sent) == 2 and sent[0] == form
    kept = sent[1]["response_format"]["json_schema"]["schema"]
    assert "maxItems" not in kept and "maxItems" in kept["items"]["properties"]


def test_only_strict_when_every_object_is_closed_and_required():
    import copy

    nested = {**SCHEMA, "additionalProperties": False}
    schema = {
        "type": "object",
        "properties": {"items": {"type": "array", "items": nested}},
        "additionalProperties": False,
        "required": ["items"],
    }

    def form(s):
        data, _ = compat.translate({**SAMPLE, "tools": [{"name": "select", "input_schema": s}]}, "a", 1)
        return data["response_format"]["json_schema"]

    assert form(schema)["strict"]
    for key in ("required", "additionalProperties"):
        changed = copy.deepcopy(schema)
        del changed["properties"]["items"]["items"][key]
        assert "strict" not in form(changed)
    assert "strict" not in form(SCHEMA)


@pytest.mark.parametrize("specific", [True, False])
async def test_exact_max_tokens_refusal_only(fake, specific):
    _, install = fake
    requests = []

    async def handler(req):
        body = json.loads(req.content)
        requests.append(body)
        if len(requests) == 1:
            message = (
                "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead."
                if specific
                else "Invalid schema"
            )
            return httpx.Response(400, json={"error": {"message": message}})
        return reply()

    install(handler)
    data = {"max_tokens": 20}
    if specific:
        await compat.complete("https://example.org/v1", "", data)
        assert requests == [data, {"max_completion_tokens": 20}]
    else:
        with pytest.raises(compat.ProviderError):
            await compat.complete("https://example.org/v1", "", data)
        assert requests == [data]


def test_omitted_usage_is_not_a_zero_bill():
    from nous.goals.cost import Line, dollars

    result = reply().json()
    del result["usage"]
    assert compat.parse(result, {}, None).usage is None
    line = Line("other", FIRST, 1, 0, 0, 0, 0, missing_usage=True)
    assert dollars(line, dict(input=1, output=1, cache_write=0, cache_read=0)) is None
    assert dollars(line, dict(input=0, output=0, cache_write=0, cache_read=0)) == 0


@pytest.mark.postgres_only
async def test_an_untouched_switch_is_not_saved_so_an_older_version_still_reads_the_row(db):
    config = settings()
    d = Directory(config, db)
    await d.load()
    p = profile()
    p.choices["critic"] = Choice(model=FIRST)
    await d.save(0, p, {}, test_new=False)
    async with db.session() as s:
        query = text("SELECT profile FROM nous_system.model_providers WHERE agent_id=:agent")
        stored = (await s.execute(query, dict(agent=config.agent_id))).scalar()
    assert "chatgpt" not in stored and "claude" not in stored
    assert "effort" not in stored and "effort" not in stored["choices"]["critic"]
    again = Directory(config, db)
    await again.load()
    assert again.profile.model_dump() == d.profile.model_dump() and not again.invalid


def test_a_home_job_does_not_follow_workers_that_left_home():
    config = settings()
    d = Directory(config, None)
    p = profile()
    p.default, p.servers[1].address = "", "https://example.org/v1"
    d.defaults["subtask"], d.defaults["heartbeat"] = FIRST, ""
    d.publish(1, p, {}, {})
    assert config.heartbeat_model == ""  # Empty: as the workers.
    p.choices["Work"] = Choice(model=SECOND)
    p.choices["heartbeat"] = Choice(local_only=True)
    d.publish(2, p, {}, {})
    assert config.background_model == SECOND and config.heartbeat_model == FIRST


@pytest.mark.postgres_only
async def test_incompatible_saved_row_is_never_reseeded_or_overwritten(db, monkeypatch):
    config = settings()
    monkeypatch.setenv("NOUS_MODEL_SERVER_URL", "https://example.org/v1")
    async with db.session() as s:
        await s.execute(
            text("""INSERT INTO nous_system.model_providers VALUES
                (:agent,1,'{"retired": true}','{}','{}')"""),
            dict(agent=config.agent_id),
        )
        await s.commit()
    original = config.model
    d = Directory(config, db)
    await d.load()
    assert (await d.summary())["invalid"] and config.model == original
    with pytest.raises(Conflict):
        await d.save(0, profile(), {}, test_new=False)
    async with db.session() as s:
        assert (
            await s.execute(
                text("SELECT profile FROM nous_system.model_providers WHERE agent_id=:agent"),
                dict(agent=config.agent_id),
            )
        ).scalar() == {"retired": True}


@pytest.mark.postgres_only
async def test_private_audit_and_failure_expiry(db, tmp_path):
    from nous.observability.work_view_retention import sweep_model_routes

    path = tmp_path / "host"
    path.write_bytes(base64.b64encode(os.urandom(32)))
    d = Directory(settings(mcp_client_key_file=str(path)), db)
    p = profile()
    p.choices["action_gate"] = Choice(model=SECOND)
    secret = "invented-replacement"
    await d.save(0, p, {"spare": secret}, actor="proxy", test_new=False)
    async with db.session() as s:
        row = (
            await s.execute(
                text("SELECT actor,key,old_value,new_value FROM nous_system.autonomy_settings_log WHERE agent_id=:a"),
                dict(a=d.agent),
            )
        ).one()
        assert row.actor == "proxy" and row.key == "models" and "Action safety check" in row.new_value
        assert secret not in str(row) and p.servers[0].address not in str(row)
        await s.execute(
            text("""INSERT INTO nous_system.model_route_events(agent_id,at,purpose,model,reason)
             VALUES(:a,now()-interval '9 days','critic','desk/tiny','Failed'),
                   (:a,now(),'critic','desk/tiny','Failed'),
                   (:a,now(),'critic','desk/tiny','Small context. Tools kept: paint')"""),
            dict(a=d.agent),
        )
        await s.commit()
    assert await sweep_model_routes(db, d.agent, 7) == 1
    result = await d.summary()
    assert len(result["events"]) == 1
    counts = next(job["counts"] for job in result["jobs"] if job["id"] == "critic")
    assert counts["failures"] == counts["trimmed"] == 1


@pytest.mark.postgres_only
async def test_switch_off_claude_keeps_compatible_tools_and_rejects_invalid_addresses(db):
    s = settings()
    d = Directory(s, db)
    await d.load()
    d.claude = True
    d.stored = AsyncMock(return_value=[("Schedule", s.model)])
    p = profile()
    p.claude = False
    p.choices["chat"] = Choice(model=s.model)
    with pytest.raises(Conflict, match="available model"):
        await d.save(0, p, {}, test_new=False)
    p.choices.clear()
    await d.save(0, p, {}, test_new=False)
    result = await d.summary()
    assert not result["missing"]
    assert all(row["available"] for row in result["jobs"] if row["needsTools"])
    app = Starlette(routes=model_routes(s, OwnerGuard(s)))
    invalid = p.model_dump()
    invalid["servers"][0]["address"] = "http://localhost/v1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.put(
            "/settings/models", headers={"X-Nous-Owner-Secret": USER_SECRET}, json={"profile": invalid, "revision": 1}
        )
    assert r.status_code == 400 and "private IP" in r.json()["error"]


@pytest.mark.parametrize(
    ("address", "name", "requested", "expected"),
    [
        ("https://api.openai.com/v1", "gpt-6.3-astra", "max", "xhigh"),
        (None, "gpt-6.3-astra", "max", "max"),
        (None, "gpt-6.3-astra", "xhigh", "xhigh"),
        (None, "gpt-5.1", "xhigh", "high"),
        (None, "zeta", "medium", None),
        ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-4-neon", "medium", "medium"),
        ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-4-neon", "max", "xhigh"),
        ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-4-helium", "medium", "medium"),
        ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash", "xhigh", "high"),
        ("http://192.168.1.4/v1", "gpt-5.5", "medium", None),
        ("https://unrelated.example/v1", "gpt-5.5", "medium", None),
        ("https://api.openai.com/v1", "other", "low", None),
    ],
)
def test_known_effort_only(address, name, requested, expected):
    payload = {**SAMPLE, "output_config": {"effort": requested}}
    assert compat.effort(payload, {"model": name}, address) == expected


def test_effort_when_off_or_default_high():
    assert compat.effort({}, {"model": "gpt-5.5"}, None, "off") == "none"
    assert compat.effort({}, {"model": "gpt-6.3-astra"}, None, "off") is None
    assert compat.effort({"thinking": {"type": "adaptive"}}, {"model": "gpt-5.5"}, None) == "high"


@pytest.mark.parametrize("purpose", ["chat", "episode_summarizer"])
@pytest.mark.parametrize(
    "refusal",
    [
        {"error": {"param": "reasoning_effort", "message": USER_SECRET}},
        [{"error": {"code": 400, "message": "Invalid reasoning_effort: max", "status": "INVALID_ARGUMENT"}}],  # Google
        {"error": {"message": "Unsupported value"}},
    ],
)
async def test_retry_effort_only_on_an_explicit_refusal_and_remember_per_model(fake, purpose, refusal):
    sent = []

    async def handler(req):
        body = json.loads(req.content)
        sent.append(body.get("reasoning_effort"))
        if len(sent) == 1:
            return httpx.Response(400, json=refusal)
        return reply("done")

    fake[1](handler)
    d = Directory(settings(), None)
    p = profile()
    p.servers[1].address = "https://api.openai.com/v1"
    p.models[1].name = "gpt-5.5"
    p.models.append(Model(server="spare", name="gpt-5.4"))
    p.choices[purpose] = Choice(fallback="stop")
    d.publish(1, p, {}, {})
    d.note = MagicMock()
    router = Router(d, None)
    for model in ("gpt-5.5", "gpt-5.5", "gpt-5.4"):
        await router.call({**SAMPLE, "model": "spare/" + model}, call_context=CallContext(purpose=purpose))
    assert sent == ["high", None, None, "high"]
    assert d._efforts("spare/gpt-5.5") == {}


@pytest.mark.parametrize(
    "purpose", ["outside_judge", "promise_gate_classifier", "promise_repeat_check", "promise_backing_check"]
)
async def test_private_job_uses_owner_choice_and_no_implicit_backup(fake, purpose):
    d = Directory(settings(outside_judge_model=SECOND, promise_gate_classifier_model=SECOND), None)
    p = profile()
    p.default = ""
    d.publish(1, p, {}, {})
    assert d.selected(purpose) == SECOND
    p.choices[purpose] = Choice(model=FIRST)
    d.publish(2, p, {}, {})
    assert d.selected(purpose) == FIRST
    assert d.fallback(purpose, FIRST) is None
    p.choices["Checks"] = Choice(fallback=SECOND)
    assert d.fallback(purpose, FIRST) == SECOND
    p.choices[purpose].local_only = True
    p.servers[1].address = "https://example.org/v1"
    assert d.fallback(purpose, FIRST) is None
    await call_background_llm_structured(
        Router(d, None),
        SECOND,
        "pick",
        "blue",
        "select",
        "pick one",
        SCHEMA,
        purpose=purpose,
    )
    assert [req.url.host for req in fake[0]] == ["192.168.1.4"]


def test_job_model_accepts_plan_and_refuses_addresses():
    assert settings(outside_judge_model="ChatGPT/zeta").outside_judge_model == "ChatGPT/zeta"
    for value in ("https://example.org", "desk/", "desk/ two", "unknown", "claude-../bad model"):
        with pytest.raises(ValueError):
            settings(promise_gate_classifier_model=value)


@pytest.mark.parametrize(
    "usage,expected",
    [
        pytest.param(
            {"prompt_tokens": 10936, "prompt_tokens_details": {"cached_tokens": 8860}},
            {"input_tokens": 2076, "cache_read_input_tokens": 8860},
            id="gemini",
        ),
        pytest.param({"prompt_tokens": 10909}, {"input_tokens": 10909}, id="gemini-absent"),
        pytest.param(
            {"prompt_tokens": 10895, "prompt_tokens_details": {"cached_tokens": 0}},
            {"input_tokens": 10895, "cache_read_input_tokens": 0},
            id="llama-cpp-zero",
        ),
        pytest.param(
            {"prompt_tokens": 15000, "prompt_tokens_details": {"cached_tokens": 12000, "cache_write_tokens": 3000}},
            {"input_tokens": 0, "cache_read_input_tokens": 12000, "cache_creation_input_tokens": 3000},
            id="openai-compatible",
        ),
        pytest.param(
            {"prompt_tokens": 20, "prompt_tokens_details": {"cached_tokens": False, "cache_write_tokens": -1}},
            {"input_tokens": 20},
            id="invalid-details",
        ),
    ],
)
def test_cache_measurements(usage, expected):
    assert compat.usage_of({"usage": usage}) == expected


def test_cached_count_without_input_is_preserved_with_a_budget_estimate():
    usage = compat.usage_of({"usage": {"prompt_tokens_details": {"cached_tokens": 8}}})
    assert usage == {"cache_read_input_tokens": 8}
    compat.budget_usage(usage, "a" * 78, "b", None)
    assert usage == {"cache_read_input_tokens": 8, "input_tokens": 12, "output_tokens": 1}


@pytest.mark.postgres_only
async def test_effort_save_reload_clear_and_log(db):
    d = Directory(settings(effort="medium", thinking_mode="adaptive"), db)
    d.claude = True
    p = Profile(effort="max", choices={"critic": Choice(effort="low")})
    await d.save(0, p, {})
    assert d.profile.effort_for("critic") == "low"
    assert d.profile.effort_for("reflection") == "max" and d.settings.effort == "medium"
    async with db.session() as s:
        change = (
            await s.execute(
                text("SELECT new_value FROM nous_system.autonomy_settings_log WHERE agent_id=:a"), {"a": d.agent}
            )
        ).scalar_one()
    assert "effort" in change and "Conversation review" in change
    again = Directory(d.settings, db)
    again.claude = True
    await again.load()
    assert again.profile.effort_for("critic") == "low" and again.profile.effort == "max"
    await again.save(1, Profile(), {})
    summary = await again.summary()
    assert summary["hostEffort"] == "medium"
    assert summary["profile"]["effort"] == ""
    levels = summary["efforts"]["claude-opus-5-6"]
    assert levels["runner"] == levels["utility"] == "medium" and levels["simple"] is None
    jobs = {job["id"]: job["effortSource"] for job in summary["jobs"]}
    assert {k for k, v in jobs.items() if v == "utility"} == {"action_gate", "compaction", "reflection"}
    assert {k for k, v in jobs.items() if v == "runner"} == {
        "chat",
        "mcp",
        "subtask",
        "team_lead",
        "goal_review",
        "continuation",
        "heartbeat",
        "background_check",
        "dag_summary",
    }
    assert jobs["share_candidates"] == "simple"
    assert len(jobs) == 48


async def test_effort_validation():
    with pytest.raises(ValueError):
        Profile(effort="unbounded")
    with pytest.raises(ValueError):
        Choice(effort="unbounded")
    for key in ("embedding", "Checks"):
        with pytest.raises(Conflict):
            await Directory(settings(), None).validate(Profile(choices={key: Choice(effort="medium")}), {})


@pytest.mark.parametrize(
    ("model", "choice", "expected"),
    [
        ("claude-haiku-4-5", "max", None),
        ("claude-future", "medium", None),
        ("claude-haiku-5-5", "xhigh", "xhigh"),
        ("claude-opus-4-5-20251101", "max", "high"),
        ("claude-sonnet-4-6", "xhigh", "high"),
        ("claude-sonnet-4-6", "max", "max"),
    ],
)
async def test_utility_effort_and_preview_keep_format(model, choice, expected):
    d = Directory(settings(), None)
    d.claude = True
    client = MagicMock(call=AsyncMock())
    api = Router(d, client)
    fmt = {"format": {"type": "json_schema", "schema": SCHEMA}}
    request = {**SAMPLE, "model": model, "output_config": fmt}
    d.publish(1, Profile(), {}, {})
    await api.call(request, call_context=CTX)
    assert client.call.await_args.args[0] is request
    d.publish(2, Profile(effort=choice), {}, {})
    await api.call(request, call_context=CTX)
    config = client.call.await_args.args[0]["output_config"]
    assert config.get("effort") == d._efforts(model)[choice] == expected
    assert config["format"] == fmt["format"] and "effort" not in fmt


async def test_utility_backup_translates_original_choice_even_after_save(fake):
    d = Directory(settings(thinking_mode="off"), None)
    p = Profile(
        effort="low",
        servers=[
            Server(name="first", address="https://api.openai.com/v1"),
            Server(name="next", address="https://generativelanguage.googleapis.com/v1beta/openai"),
        ],
        models=[Model(server="first", name="gpt-5.1"), Model(server="next", name="gemini-4-neon")],
    )
    p.choices[CTX.job] = Choice(effort="max", fallback=p.models[1].id)
    d.publish(1, p, {}, {})
    d.note = MagicMock()
    sent = []

    def respond(req):
        sent.append(json.loads(req.content).get("reasoning_effort"))
        if len(sent) == 1:
            d.publish(2, p.model_copy(update={"choices": {}}), {}, {})
            return httpx.Response(503)
        return reply()

    fake[1](respond)
    api = Router(d, None)
    request = {"model": p.models[0].id, "messages": SAMPLE["messages"]}
    for _ in range(2):
        await api.call(request, call_context=CTX)
    assert sent == ["high", "xhigh", "low"]
    assert "output_config" not in request
    assert d._efforts(p.models[0].id)["max"] == "high"
    assert d._efforts(p.models[1].id)["max"] == "xhigh"
    assert d._efforts("ChatGPT/gpt-5.1")["simple"] == "none"
    p.models[0].name = "gpt-6-sol"
    preview = d._efforts(p.models[0].id)
    assert preview["max"] == "xhigh" and preview["tools"]["max"] == "none"
