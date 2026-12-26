"""Google-compatible tool history stays private to the Google transport."""

import json
import logging
from copy import deepcopy

import httpx
import pytest

from nous.api.anthropic_client import HttpxAnthropicClient
from nous.llm import openai_compat
from tests.test_model_providers import SECOND
from tests.test_model_tools import PAYLOAD, event, mock_server, sse, tool  # noqa: F401

GOOGLE = "https://generativelanguage.googleapis.com/v1beta/openai"
SIGNATURE = "opaque-test-value/" + "x" * 460
SKIP = "skip_thought_signature_validator"
TOOLS = [
    {"name": name, "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}
    for name in ("weather", "clock")
]
QUESTION = {**PAYLOAD, "tools": TOOLS}


def calls(signature=SIGNATURE):
    first, second = [
        {"id": name + "-remote", "type": "function", "function": {"name": name, "arguments": '{"city":"Lyon"}'}}
        for name in ("weather", "clock")
    ]
    first["extra_content"] = {"google": {"thought_signature": signature}}
    return [first, second]


def follow(blocks):
    results = [{"type": "tool_result", "tool_use_id": b["id"], "content": "done"} for b in blocks]
    return {
        **QUESTION,
        "messages": [
            *QUESTION["messages"],
            {"role": "assistant", "content": blocks},
            {"role": "user", "content": results},
        ],
    }


@pytest.mark.parametrize("streaming", [True, False])
async def test_two_calls_round_trip_and_switch_to_claude(mock_server, streaming, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    sent = []

    def google(req):
        data = json.loads(req.content)
        sent.append(data)
        if len(sent) == 1:
            if streaming:
                first, second = calls()
                return sse(
                    event({"role": "assistant", "tool_calls": [first]}),
                    event({"role": "assistant", "tool_calls": [second]}),
                    event({"role": "assistant"}, "stop"),
                )
            return httpx.Response(
                200, json={"choices": [{"message": {"tool_calls": calls()}, "finish_reason": "tool_calls"}]}
            )
        previous = data["messages"][-3]["tool_calls"]
        if (
            req.url.host == "generativelanguage.googleapis.com"
            and previous[0].get("extra_content") != calls()[0]["extra_content"]
        ):
            return httpx.Response(400, json={"error": {"message": "missing signature"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "sunny"}, "finish_reason": "stop"}]})

    api, ctx = mock_server(google)
    directory = api.directory
    directory.profile.servers[0].address = GOOGLE
    if streaming:
        events = [e async for e in api.stream(QUESTION, call_context=ctx)]
        assert SIGNATURE not in repr(events)
        started = [e for e in events if e.type == "tool_start"]
        inputs = [json.loads(e.text) for e in events if e.type == "tool_input_delta"]
        blocks = [
            dict(type="tool_use", name=e.tool_name, id=e.tool_id, input=v) for e, v in zip(started, inputs, strict=True)
        ]
        assert events[-2].stop_reason == "tool_use"
    else:
        blocks = (await api.call(QUESTION, call_context=ctx)).content
    assert [b["name"] for b in blocks] == ["weather", "clock"]
    assert all(b["input"] == {"city": "Lyon"} for b in blocks)
    assert len({b["id"] for b in blocks}) == 2
    assert all(set(b) == {"type", "name", "id", "input"} for b in blocks)
    history = follow(blocks)
    prior = deepcopy(history)
    assert (await api.call(history, call_context=ctx)).content[0]["text"] == "sunny"
    messages = sent[1]["messages"]
    returned = messages[-3]["tool_calls"]
    assert "extra_content" not in returned[1]
    assert [c["id"] for c in returned] == [m["tool_call_id"] for m in messages[-2:]]
    await api.call({**history, "model": SECOND}, call_context=ctx)
    assert "extra_content" not in repr(sent[-1]) and SIGNATURE not in repr(sent[-1])
    assert history == prior and SIGNATURE not in caplog.text

    bodies = []

    def claude(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"})

    directory.claude = True
    api.claude = HttpxAnthropicClient(directory.settings)
    switched = {**history, "model": "claude-other"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(claude), base_url="https://test.invalid") as client:
        api.claude._http = client
        await api.call(switched, call_context=ctx)
    assert bodies == [{**prior, "model": "claude-other"}]
    assert SIGNATURE not in repr(bodies) and "extra_content" not in repr(bodies)


async def test_foreign_history_placeholder_only_on_first_call_per_message_and_only_at_google(mock_server):  # noqa: F811
    sent = []

    def respond(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

    api, ctx = mock_server(respond)
    api.directory.profile.servers[0].address = GOOGLE
    blocks = [dict(type="tool_use", id=f"toolu_{i}", name="weather", input={"city": "Lyon"}) for i in range(3)]
    history = follow(blocks[:2])
    history["messages"].extend(follow(blocks[2:])["messages"][-2:])
    await api.call(history, call_context=ctx)
    a, b = [m["tool_calls"] for m in sent[0]["messages"] if "tool_calls" in m]
    assert a[0]["extra_content"] == b[0]["extra_content"] == {"google": {"thought_signature": SKIP}}
    assert "extra_content" not in a[1]
    for address in ("https://generativelanguage.googleapis.com.example.org", "http://10.2.3.4/v1"):
        api.directory.profile.servers[1].address = address
        await api.call({**history, "model": SECOND}, call_context=ctx)
        assert "extra_content" not in repr(sent[-1])


async def test_call_fragments_by_id_and_unidentifiable_call_rejected(mock_server):  # noqa: F811
    fragments = [tool(0, "paint", '{"color":'), tool(0, None, '"red"}')]
    for call in fragments:
        del call["index"]
    api, ctx = mock_server(lambda req: sse(*(event({"tool_calls": [v]}) for v in fragments), event({}, "stop")))
    answer = await api.call_streaming_aggregated(PAYLOAD, call_context=ctx)
    assert answer.content[0]["input"] == {"color": "red"}
    del fragments[1]["id"]
    with pytest.raises(openai_compat.ProviderError):
        await api.call_streaming_aggregated(PAYLOAD, call_context=ctx)


@pytest.mark.parametrize(
    "origin,signature", [(GOOGLE, "x" * 8193), ("https://example.org", SIGNATURE)], ids=["oversized", "other-server"]
)
async def test_oversized_or_foreign_signature_is_not_forwarded(mock_server, origin, signature):  # noqa: F811
    sent = []

    def respond(req):
        sent.append(json.loads(req.content))
        return httpx.Response(
            200, json={"choices": [{"message": {"tool_calls": calls(signature)}, "finish_reason": "tool_calls"}]}
        )

    api, ctx = mock_server(respond)
    server = api.directory.profile.servers[0]
    server.address = origin
    result = await api.call(QUESTION, call_context=ctx)
    server.address = GOOGLE
    await api.call(follow(result.content), call_context=ctx)
    first, second = sent[1]["messages"][-3]["tool_calls"]
    assert first["extra_content"] == {"google": {"thought_signature": SKIP}}
    assert "extra_content" not in second and signature not in repr(sent[1])
