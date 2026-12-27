"""Chat Completions over an in-process transport. No tokens or live servers."""

import json
from dataclasses import replace
from unittest.mock import MagicMock

import httpx
import pytest

from nous.api.execution_context import TurnModel
from nous.llm import chat, openai_compat
from nous.llm.directory import Directory
from nous.llm.jobs import Choice
from nous.llm.router import Router
from nous.observability.model_calls import CallContext
from tests.test_model_providers import FIRST, SAMPLE, SCHEMA, SECOND, profile, settings

PAYLOAD = {**SAMPLE, "tools": [{"name": "paint", "input_schema": SCHEMA, "defer_loading": True}]}
USAGE = {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 19}


def event(delta, reason=None):
    return {"choices": [{"delta": delta, "finish_reason": reason}]}


def sse(*chunks):
    data = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
    return httpx.Response(200, text=data + "data: [DONE]\n\n")


def tool(index, name, args):
    return {"id": "repeat", "index": index, "function": {"name": name, "arguments": args}}


@pytest.fixture
def mock_server(monkeypatch):
    def make(handler, backup="stop", probes=None):
        monkeypatch.setattr(
            openai_compat, "guarded_client", lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )
        d = Directory(settings(), None)
        p = profile()
        p.choices["chat"] = Choice(model=FIRST, fallback=backup)
        d.publish(1, p, {}, probes or {})
        d.note = MagicMock()
        return Router(d, MagicMock()), CallContext(purpose="chat", turn_model=TurnModel())

    return make


@pytest.mark.parametrize(("address", "seconds"), [("http://10.1.2.3/v1", 300), ("https://models.example/v1", 60)])
async def test_a_home_server_gets_time_to_read_a_long_conversation(monkeypatch, address, seconds):
    waits = []

    def client(*a, timeout, **kw):
        waits.append(timeout)
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda req: sse(event({"content": "Hello"}, "stop"))))

    monkeypatch.setattr(openai_compat, "guarded_client", client)
    assert [c async for c in chat._sse(address, "", {}, None)]
    with pytest.raises(openai_compat.ProviderError):  # the made-up answer is a stream, only the wait matters here
        await openai_compat.request(address, "", "/chat/completions", {})
    assert [(w.read, w.connect) for w in waits] == [(seconds, 10)] * 2


async def test_a_pinned_claude_backup_drops_thinking_for_a_forced_tool(mock_server):
    api, ctx = mock_server(lambda req: sse(), backup="claude-other")
    ctx.turn_model.backup = "claude-other"
    forced = {**PAYLOAD, "thinking": {"type": "adaptive"}, "tool_choice": {"type": "tool", "name": "paint"}}
    [(sent, _, _)] = api._turns(forced, ctx)
    assert sent["model"] == "claude-other" and "thinking" not in sent and "thinking" in forced


async def test_interleaved_stream_pairs_by_index_and_mints_ids(mock_server):
    def handle(req):
        data = json.loads(req.content)
        assert data["stream"] and data["max_tokens"] == 64 and data["model"] == "tiny"
        assert data["tools"] == [
            {"type": "function", "function": {"name": "paint", "parameters": SCHEMA, "description": ""}}
        ]
        assert not {"thinking", "output_config", "system"} & data.keys()
        assert data["messages"][0] == {"role": "system", "content": "Sort words"}
        return sse(
            event({"content": "Hello"}),
            event({"tool_calls": [tool(1, "paint", '{"color":'), tool(0, "pa", '{"color":"red')]}),
            event({"tool_calls": [tool(0, "int", '"}'), tool(1, None, '"blue"}')]}, "tool_calls"),
            {"choices": [], "usage": USAGE},
        )

    api, ctx = mock_server(handle)
    results = [ev async for ev in api.stream(PAYLOAD, call_context=ctx)]
    ids = [ev.tool_id for ev in results if ev.type == "tool_start"]
    assert len(set(ids)) == 2 and all(i.startswith("toolu_") for i in ids)
    assert [json.loads(ev.text)["color"] for ev in results if ev.type == "tool_input_delta"] == ["red", "blue"]
    assert results[-2].stop_reason == "tool_use" and results[-2].usage == {"output_tokens": 7}
    assert next(ev.usage for ev in results if ev.type == "message_start") == {"input_tokens": 12}
    answer = await api.call_streaming_aggregated(PAYLOAD, call_context=ctx)
    assert answer.content[0]["text"] == "Hello" and answer.usage == {"input_tokens": 12, "output_tokens": 7}
    assert not set(ids) & {b["id"] for b in answer.content[1:]}
    follow = {
        **PAYLOAD,
        "messages": [
            *PAYLOAD["messages"],
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "private"}, *answer.content]},
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": b["id"],
                        "content": [{"type": "text", "text": "ok"}, {"type": "tool_reference", "tool_name": "x"}],
                    }
                    for b in answer.content[1:]
                ],
            },
        ],
    }
    sent = chat.translate(follow, profile().model(FIRST), {}, False)["messages"]
    assert "private" not in str(sent) and "tool_reference" not in str(sent)
    assert [v["id"] for v in sent[-3]["tool_calls"]] == [r["tool_call_id"] for r in sent[-2:]]


@pytest.mark.parametrize(
    "name,args",
    [("other", "{}"), ("paint", "{"), ("paint", "{}"), ("paint", '{"color":123}'), ("paint", '{"color":"ok","x":NaN}')],
)
async def test_invalid_parallel_call_releases_no_tools(name, args, mock_server):
    api, ctx = mock_server(
        lambda req: sse(event({"tool_calls": [tool(0, "paint", '{"color":"red"}'), tool(1, name, args)]}, "tool_calls"))
    )
    ctx = replace(ctx, turn_model=None)
    seen = []
    with pytest.raises(openai_compat.ProviderError):
        async for ev in api.stream(PAYLOAD, call_context=ctx):
            seen.append(ev)
    assert not seen


@pytest.mark.parametrize("args", [{}, {"color": None}, {"color": 123}])
async def test_a_turn_lets_dispatch_answer_imperfect_arguments(args, mock_server):
    api, ctx = mock_server(lambda req: sse(event({"tool_calls": [tool(0, "paint", json.dumps(args))]}, "tool_calls")))
    result = await api.call_streaming_aggregated(PAYLOAD, call_context=ctx)
    assert result.stop_reason == "tool_use" and result.content[0]["input"] == args
    forced = {**PAYLOAD, "tool_choice": {"type": "tool", "name": "paint"}}
    with pytest.raises(openai_compat.ProviderError):
        await api.call_streaming_aggregated(forced, call_context=ctx)


@pytest.mark.parametrize(
    "name,args,why",
    [("other", "{}", "Model called a tool it was not given"), ("paint", "{", "Model sent broken tool arguments")],
)
async def test_a_turn_still_refuses_unknown_tools_and_broken_json(name, args, why, mock_server):
    api, ctx = mock_server(lambda req: sse(event({"tool_calls": [tool(0, name, args)]}, "tool_calls")))
    with pytest.raises(openai_compat.ProviderError, match=why):
        await api.call_streaming_aggregated(PAYLOAD, call_context=ctx)


async def test_length_never_executes_even_complete_json(mock_server):
    api, ctx = mock_server(lambda req: sse(event({"tool_calls": [tool(0, "paint", '{"color":"red"}')]}, "length")))
    result = await api.call_streaming_aggregated(PAYLOAD, call_context=ctx)
    assert not result.content and result.stop_reason == "max_tokens"


async def test_switch_before_text_stays_on_backup(mock_server):
    targets = []

    def respond(req):
        targets.append(req.url.host)
        if len(targets) == 1:
            return httpx.Response(503)
        return sse(event({"content": "ok"}, "stop"))

    api, ctx = mock_server(respond, SECOND)
    for _ in range(2):
        assert [ev.text async for ev in api.stream(PAYLOAD, call_context=ctx) if ev.type == "text_delta"] == ["ok"]
        assert ctx.turn_model.name == SECOND
    assert targets == ["192.168.1.4", "10.4.0.3", "10.4.0.3"]
    api.directory.note.assert_called_once()


async def test_no_switch_after_visible_delta(mock_server):
    api, ctx = mock_server(lambda req: sse(event({"content": "partial"})), SECOND)
    seen = []
    with pytest.raises(openai_compat.ProviderError):
        async for ev in api.stream(PAYLOAD, call_context=ctx):
            seen.append(ev.text)
    assert seen[-1] == "partial" and ctx.turn_model.name == FIRST
    assert api.directory.note.call_args.args[2] is None


async def test_close_interrupts_upstream(mock_server):
    class Body(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield ("data: " + json.dumps(event({"content": "a"})) + "\n\n").encode()
            pytest.fail("stream read past cancellation")

        async def aclose(self):
            self.closed = True

    body = Body()
    api, ctx = mock_server(lambda req: httpx.Response(200, stream=body), SECOND)
    stream = api.stream(PAYLOAD, call_context=ctx)
    assert (await anext(stream)).type == "text_block_start"
    assert (await anext(stream)).text == "a"
    await stream.aclose()
    assert body.closed
    api.directory.note.assert_not_called()


async def test_no_sse_model_still_answers_and_converts_media(mock_server):
    def handle(req):
        data = json.loads(req.content)
        assert "stream" not in data
        assert data["messages"][-1]["content"] == "[image unavailable to this model]"
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]})

    api, ctx = mock_server(handle, probes={FIRST: {"stream": False, "images": False}})
    picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "YWJj"}}
    payload = {**PAYLOAD, "messages": [{"role": "user", "content": [picture]}]}
    assert [ev.text async for ev in api.stream(payload, call_context=ctx) if ev.type == "text_delta"] == ["ok"]
    assert "data:image/png;base64,YWJj" in str(chat.translate(payload, profile().model(FIRST), {}, False))


def test_context_keeps_requested_tools_and_caps_output():
    data = {
        "messages": [{"role": "user", "content": "review"}],
        "max_tokens": 1000,
        "tools": [{"function": {"name": "optional", "description": "x" * 2400}}, {"function": {"name": "finish"}}],
    }
    note = chat.fit(data, 768, {"finish"})
    assert "finish" in note and len(data["tools"]) == 1 and 0 < data["max_tokens"] < 768
    with pytest.raises(openai_compat.ProviderError, match="context"):
        chat.fit(data, 128, {"finish"})


async def test_retry_rechecks_network_and_only_relaxes_schema(mock_server):
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        if len(calls) == 1:
            return httpx.Response(
                400, json={"error": {"param": "max_tokens", "message": "use max_completion_tokens instead"}}
            )
        if len(calls) == 2:
            return httpx.Response(400, json={"error": {"message": "maxItems"}})
        return sse(event({"tool_calls": [tool(0, "paint", '{"colors":[1,2]}')]}, "tool_calls"))

    api, ctx = mock_server(handler)
    schema = {"type": "object", "properties": {"colors": {"type": "array", "maxItems": 1}}}
    payload = {**PAYLOAD, "tools": [{"name": "paint", "input_schema": schema}]}
    with pytest.raises(openai_compat.ProviderError):
        await api.call_streaming_aggregated(payload, call_context=replace(ctx, turn_model=None))
    assert len(calls) == 3 and calls[1]["max_completion_tokens"] == 64
    assert "maxItems" not in str(calls[2]["tools"]) and "maxItems" in str(schema)

    def changed(req):
        api.directory.profile.servers[0].address = "https://changed.example.org"
        return httpx.Response(400, json={"error": {"message": "maxItems"}})

    api, ctx = mock_server(changed)
    with pytest.raises(openai_compat.ProviderError, match="settings changed"):
        await api.call_streaming_aggregated(payload, call_context=ctx)


async def test_switch_to_claude_keeps_pair_and_drops_signature(mock_server):
    from unittest.mock import AsyncMock

    api, ctx = mock_server(lambda req: httpx.Response(503), "claude-other")
    api.directory.claude = True
    api.claude.call = AsyncMock()
    pair = {"type": "tool_use", "name": "paint", "id": "toolu_before", "input": {"color": "blue"}}
    history = [
        *PAYLOAD["messages"],
        {"role": "assistant", "content": [{"type": "thinking", "signature": "private"}, pair]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_before", "content": "ok"}]},
    ]
    await api.call({**PAYLOAD, "messages": history}, call_context=ctx)
    sent = api.claude.call.await_args.args[0]
    assert sent["messages"][1]["content"] == [pair] and sent["messages"][-1] == history[-1]
    assert ctx.turn_model.name == "claude-other" and "private" in str(history)


async def test_per_review_local_policy_applies_to_worker_call(mock_server):
    def blocked(req):
        pytest.fail("must not send review data off the home network")

    api, _ = mock_server(blocked)
    api.directory.profile.servers[0].address = "https://server.example.org"
    api.directory.profile.choices["goal_review"] = Choice(local_only=True)
    with pytest.raises(openai_compat.ProviderError, match="home network"):
        await api.call(PAYLOAD, call_context=CallContext(purpose="subtask", review=True))


async def test_retrieval_and_compaction_use_selected_window(mock_server):
    from nous.api.compaction import ConversationCompactor
    from nous.cognitive.context import ContextEngine

    api, _ = mock_server(lambda req: pytest.fail())
    d = api.directory
    d.settings._model_providers = d
    d.profile.model(FIRST).context = 8192
    d.profile.model(SECOND).context = 1_000_000
    d.settings.compaction_enabled = True
    d.settings.budget_scale_enabled = True
    c = ConversationCompactor(d.settings)
    assert c.should_compact(100, 7000, FIRST) and not c.should_compact(100, 7000, SECOND)
    assert c.keep_recent(FIRST) == 1638
    engine = object.__new__(ContextEngine)
    engine._settings = d.settings
    assert engine._scaled_budget(100, SECOND) == 250 and engine._scaled_budget(100, FIRST) == 100
    from unittest.mock import AsyncMock

    c._checkpoint = AsyncMock(return_value="synthetic checkpoint")
    c._validate_summary = lambda result: True
    assert await c._summarize([{"role": "user", "content": "input " * 7500}], None, None) == "synthetic checkpoint"
    assert c._checkpoint.await_count > 1 and c._checkpoint.await_args.args[1] == "synthetic checkpoint"


async def test_probe_and_incompatible_models(mock_server):
    from unittest.mock import AsyncMock

    from nous.llm.directory import Conflict

    def respond(req):
        data = json.loads(req.content)
        if data.get("stream"):
            return sse(event({"content": "blue"}, "stop"))
        return httpx.Response(400, json={"error": {"message": "unsupported"}})

    api, _ = mock_server(respond)
    d = api.directory
    d.stored = AsyncMock(return_value=[])
    capabilities = await openai_compat.probe(d.profile.servers[0], "tiny", "")
    assert capabilities["stream"] and capabilities["images"] is False and capabilities["tools"] is False
    with pytest.raises(Conflict, match="call tools"):
        await d.validate(d.profile, {FIRST: {"tools": False}})
    d.profile.choices["file_analysis"] = Choice(model=FIRST)
    with pytest.raises(Conflict, match="read images"):
        await d.validate(d.profile, {FIRST: {"images": False}})


@pytest.mark.postgres_only
@pytest.mark.parametrize("streaming", [True, False])
async def test_bill_rejected_reply_and_backup_separately(db, mock_server, streaming):
    from test_model_call_recorder import _recorder, _rows

    def respond(req):
        first = req.url.host == "192.168.1.4"
        block = {"tool_calls": [tool(0, "paint", "{")]} if first else {"content": "done"}
        stop = "tool_calls" if first else "stop"
        if streaming:
            return sse(event(block, stop), {"choices": [], "usage": USAGE})
        return httpx.Response(200, json={"choices": [{"message": block, "finish_reason": stop}], "usage": USAGE})

    api, ctx = mock_server(respond, SECOND)
    writer, recorder = _recorder(db, api.directory.agent)
    api.set_recorder(recorder)
    if streaming:
        events = [e async for e in api.stream(PAYLOAD, call_context=ctx)]
        assert not any(e.type == "tool_start" for e in events)
        assert sum((e.usage or {}).get("output_tokens", 0) for e in events) == 14
        assert sum((e.usage or {}).get("input_tokens", 0) for e in events) == 24
    else:
        response = await api.call(PAYLOAD, call_context=ctx)
        assert response.usage == {"input_tokens": 24, "output_tokens": 14}
    await writer.drain(5)
    rows = await _rows(db, api.directory.agent)
    assert len(rows) == 2 and {r["model"] for r in rows} == {FIRST, SECOND}
    assert not any(r["usage_estimated"] for r in rows)
    assert all(r["input_uncached"] == 12 and r["output_tokens"] == 7 for r in rows)
    assert {r["status"] for r in rows} == {"error", "ok"}


@pytest.mark.postgres_only
@pytest.mark.parametrize("mode", ["call", "stream", "partial", "no-options"])
async def test_missing_token_counts_are_estimated_for_the_budget(db, mock_server, mode):
    from test_model_call_recorder import _recorder, _rows

    def respond(req):
        if mode == "no-options" and "stream_options" in json.loads(req.content):
            return httpx.Response(400, json={"error": {"param": "stream_options"}})
        message = {"content": "This short reply still costs tokens."}
        if mode == "call":
            return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}]})
        chunks = [event(message, "stop")]
        if mode == "partial":
            chunks.append({"choices": [], "usage": {"prompt_tokens": 567}})
        return sse(*chunks)

    api, ctx = mock_server(respond)
    writer, recorder = _recorder(db, api.directory.agent)
    api.set_recorder(recorder)
    if mode == "call":
        counts = (await api.call(PAYLOAD, call_context=ctx)).usage
    else:
        counts = {}
        async for part in api.stream(PAYLOAD, call_context=ctx):
            counts.update(part.usage or {})
    assert counts["input_tokens"] > 0 and counts["output_tokens"] > 0
    if mode == "partial":
        assert counts["input_tokens"] == 567
    await writer.drain(5)
    row, = await _rows(db, api.directory.agent)
    assert row["usage_estimated"] and row["input_uncached"] == counts["input_tokens"]
    assert row["output_tokens"] == counts["output_tokens"]


@pytest.mark.parametrize("from_claude", [True, False])
async def test_midsession_backup_keeps_loaded_tools_in_both_directions(mock_server, from_claude):
    from unittest.mock import AsyncMock

    from nous.api.models import ApiResponse
    from nous.api.tool_loading import ToolLoadingConfig, open_window

    native = "claude-opus-5-5"
    primary, backup = (native, FIRST) if from_claude else (FIRST, native)
    calls = []

    def provider(req):
        body = json.loads(req.content)
        calls.append(body)
        if not from_claude:
            return httpx.Response(503)
        return httpx.Response(200, json={"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]})

    api, _ = mock_server(provider)
    api.directory.claude = True
    api.directory.profile.choices["chat"] = Choice(model=primary, fallback=backup)
    api.claude.supports_deferred_tools = True
    api.claude.call = AsyncMock(
        side_effect=RuntimeError("unavailable") if from_claude else None,
        return_value=ApiResponse(content=[{"type": "text", "text": "done"}], stop_reason="end_turn", usage={}),
    )
    tools = [{"name": name, "input_schema": {"type": "object"}} for name in ("bash", "canvas", "paint")]
    w = open_window(ToolLoadingConfig(mode="on"), "chat", tools)
    w.request_tools()
    loaded = w.answer("load_tools", {"names": ["paint"]})
    messages = [
        {"role": "assistant", "content": [{"type": "tool_use", "name": "load_tools", "id": "t", "input": {}}]},
        {"role": "user", "content": [loaded.result("t")]},
    ]
    request = {**SAMPLE, "model": primary, "messages": messages, "tools": w.request_tools()}
    original = json.dumps(request)
    ctx = CallContext(purpose="chat", turn_model=TurnModel(), tool_window=w)
    for _ in range(2):
        await api.call(request, call_context=ctx)
        assert ctx.turn_model.name == backup
    assert json.dumps(request) == original
    assert len(calls) == (2 if from_claude else 1)
    for data in calls:
        assert [t["function"]["name"] for t in data["tools"]] == ["bash", "load_tools", "paint"]
        assert "tool_reference" not in str(data) and "Loaded: paint." in str(data)
    for call in api.claude.call.call_args_list:
        assert call.args[0]["messages"] == messages
        assert call.args[0]["tools"] == request["tools"]


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("code", ["exceed_context_size_error", "context_length_exceeded"])
async def test_context_refusal_does_not_retry_or_echo_provider_text(mock_server, streaming, code, caplog):
    sent = []

    def provider(req):
        sent.append(req)
        error = {"type": code, "message": "invented-private", "n_ctx": 2048, "n_prompt_tokens": 4567}
        return httpx.Response(400, json={"error": error})

    api, ctx = mock_server(provider)
    if streaming:
        [event] = [ev async for ev in api.stream(PAYLOAD, call_context=ctx)]
        assert event.failure == "context"
        message = event.text
    else:
        with pytest.raises(openai_compat.ContextFull) as failure:
            await api.call(PAYLOAD, call_context=ctx)
        message = str(failure.value)
    assert len(sent) == 1
    assert "4,567" in message and "2,048" in message and "Limits and tools" in message
    assert "invented-private" not in caplog.text + message
    assert "Context limit exceeded" in caplog.text


async def test_home_context_discovery_preserves_owner_entry(mock_server):
    def models(req):
        return httpx.Response(200, json={"data": [{"id": "tiny", "meta": {"n_ctx": 131072}}]})

    api, _ = mock_server(models)
    d = api.directory
    assert (await d.discover("desk"))[0]["context"] == 131072
    d.profile.model(FIRST).context = 8192
    assert (await d.discover("desk"))[0]["context"] == 8192


def test_backup_changed_after_a_native_turn_started(mock_server):
    from nous.api.tool_loading import ToolLoadingConfig, open_window

    api, _ = mock_server(lambda req: pytest.fail("unexpected request"))
    api.directory.claude = True
    api.claude.supports_deferred_tools = True
    native = "claude-sonnet-5-6"
    profile = api.directory.profile
    profile.choices["chat"] = Choice(model=native, fallback="stop")
    tools = [{"name": name, "input_schema": {"type": "object"}} for name in ("bash", "paint", "canvas")]
    window = open_window(ToolLoadingConfig(mode="on"), "chat", tools)
    ctx = CallContext(purpose="chat", tool_window=window)
    sent = {**SAMPLE, "model": native, "tools": window.request_tools()}
    [(first, _, _)] = api._turns(sent, ctx)
    assert first is sent
    loaded = window.answer("load_tools", {"names": ["paint"]})
    sent["messages"] = [{"role": "user", "content": [loaded.result("t")]}]
    sent["tools"] = window.request_tools()
    for target in (FIRST, "claude-unverified"):
        profile.choices["chat"] = Choice(model=native, fallback=target)
        (_, _, _), (backup, _, _) = api._turns(sent, ctx)
        assert [t["name"] for t in backup["tools"]] == ["bash", "load_tools", "paint"]
        assert "defer_loading" not in str(backup) and "tool_reference" not in str(backup)
        assert "tool_reference" in str(sent)


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    "details,expected",
    [
        ({"cached_tokens": 0}, (12, 0, None)),
        ({}, (12, None, None)),
        ({"cached_tokens": 8}, (4, 8, None)),
        ({"cached_tokens": 6, "cache_write_tokens": 4}, (2, 6, 4)),
        ({"cache_write_tokens": 3}, (9, None, 3)),
        ({"cached_tokens": 14, "cache_write_tokens": 2}, (0, 12, 0)),
    ],
)
async def test_stream_split_usage_is_disjoint_and_preserves_coverage(db, mock_server, details, expected):
    from test_model_call_recorder import _recorder, _rows

    from nous.api.runner import billed_input
    from nous.observability.model_calls import cache_state

    def respond(req):
        return sse(event({"content": "ok"}, "stop"), {"usage": USAGE}, {"usage": {"prompt_tokens_details": details}})

    api, ctx = mock_server(respond)
    writer, recorder = _recorder(db, api.directory.agent)
    api.set_recorder(recorder)
    counts = {}
    async for part in api.stream(PAYLOAD, call_context=ctx):
        counts.update(part.usage or {})
    await writer.drain(5)
    (row,) = await _rows(db, api.directory.agent)
    assert (row["input_uncached"], row["cache_read"], row["cache_write"]) == expected
    assert row["input_total"] == 12 and row["output_tokens"] == 7
    assert billed_input(counts) == 12 - (expected[1] or 0)
    assert cache_state(counts) == ("read" if expected[1] else "written" if expected[2] else None)


@pytest.mark.parametrize("initial", ["", "low"])
async def test_effort_pinned_across_steps_and_resolved_by_job(mock_server, initial):
    api, _ = mock_server(lambda req: sse())
    ctx = CallContext(purpose="subtask", review=True, turn_model=TurnModel())
    p = profile()
    p.choices["goal_review"] = Choice(effort=initial)
    api.directory.publish(1, p, {}, {})
    request = {**PAYLOAD, "model": "claude-opus-5-6"}

    def level(context):
        sent, *_ = next(api._turns(request, context))
        return sent["output_config"]["effort"]

    assert level(ctx) == (initial or "high")
    api.directory.publish(2, p.model_copy(update={"effort": "medium", "choices": {}}), {}, {})
    assert level(ctx) == (initial or "high")
    assert level(CallContext(purpose="subtask", review=True, turn_model=TurnModel())) == "medium"
    assert PAYLOAD["output_config"]["effort"] == "high"
