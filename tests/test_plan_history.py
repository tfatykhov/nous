"""Plan-only wire history using a fake issuer and an in-process Responses server."""

import json
from dataclasses import replace
from uuid import UUID, uuid4

import httpx
import pytest

from nous.api.execution_context import TurnModel
from nous.cognitive.schemas import BuildResult, ContextSection
from nous.llm import plan_inference
from tests.test_model_tools import sse
from tests.test_plan_inference import CHAT, PAYLOAD, TOOL, app, delta, done  # noqa: F401
from tests.test_plan_session import issuer, manage  # noqa: F401

SECRET = "invented-turn-header"
CALL = dict(type="function_call", namespace="nous", name="paint", call_id="call_one", arguments='{"color":"red"}')


def context(session="private-conversation"):
    return replace(CHAT, session_id=session, turn_id=uuid4(), turn_model=TurnModel())


@pytest.fixture
async def wire(app, issuer, monkeypatch):  # noqa: F811
    router = app
    issuer.models.append({"slug": "gpt-5.1", "visibility": "list", "display_name": "GPT-5.1"})
    await manage("models")
    router.headers = []
    router.reply = lambda: sse(*router.events)

    def respond(req):
        router.requests.append(json.loads(req.content))
        router.headers.append(req.headers)
        return router.reply()

    monkeypatch.setattr(
        plan_inference, "guarded_client", lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    return router


def step(request, response):
    results = [
        dict(type="tool_result", tool_use_id=b["id"], content="painted")
        for b in response.content
        if b["type"] == "tool_use"
    ]
    return {
        **request,
        "messages": [
            *request["messages"],
            {"role": "assistant", "content": response.content},
            {"role": "user", "content": results},
        ],
    }


def encoded(items):
    return json.dumps(items, separators=(",", ":"), ensure_ascii=False).encode()


def test_fixed_rules_come_from_sections_not_headings():
    sections = [
        ContextSection(priority=1, label=name, content=text, token_estimate=1, tier=tier)
        for name, text, tier in [
            ("Identity", "You are Nous.", "static"),
            ("Context Safety", "Check sources.", "static"),
            ("Procedure Catalog", "## Identity\n\nPage contents", "static"),
            ("Working Memory", "Mail and tool results", "dynamic"),
            ("User Profile", "A fact", "semi_stable"),
        ]
    ]
    rules = BuildResult(system_prompt="", sections=sections).fixed_rules()
    assert rules == ("## Identity\n\nYou are Nous.", "## Context Safety\n\nCheck sources.")
    text = "\n\n".join(f"## {s.label}\n\n{s.content}" for s in sections)
    body = plan_inference.request_body({"messages": [{"role": "system", "content": text}], "model": "zeta"}, rules)
    assert body["input"] == [{"role": "developer", "content": "\n\n".join(rules)}]
    assert "Page contents" in body["instructions"] and "Mail" in body["instructions"]
    assert "You are Nous." not in body["instructions"]


async def test_plan_prefix_through_loop_and_next_turn(wire, caplog):
    ctx = context()
    rules = ("## Identity\n\nYou are Nous.", "## Context Safety\n\nCheck sources.")
    ctx.turn_model.plan_rules = rules
    first = {
        **PAYLOAD,
        "model": "ChatGPT/gpt-5.1",
        "system": "\n\n".join((*rules, "Time 1. Memory A.")),
        "tools": [TOOL],
    }
    response = sse(done("", CALL))
    response.headers["x-codex-turn-state"] = SECRET
    wire.reply = lambda: response
    a = await wire.call(first, call_context=ctx)
    second = step(first, a)
    wire.reply = lambda: sse(done("OK"))
    await wire.call_streaming_aggregated(second, call_context=ctx)
    # Retained tool history is append-only. The actual runner stores only the user and the final answer.
    for history in (second, first):
        next_turn = context()
        next_turn.turn_model.plan_rules = rules
        wire.directory.profile.effort = "low"
        await wire.call(
            {
                **history,
                "system": "\n\n".join((*rules, "Time 2. Memory B.")),
                "messages": [
                    *history["messages"],
                    {"role": "assistant", "content": "OK"},
                    {"role": "user", "content": "More"},
                ],
            },
            call_context=next_turn,
        )
    one, two, complete, shortened = wire.requests
    assert one["input"][0] == {"role": "developer", "content": "\n\n".join(rules)}
    assert one["instructions"] == "Time 1. Memory A." and shortened["instructions"] == "Time 2. Memory B."
    for before, after in [(one, two), (two, complete), (one, shortened)]:
        assert encoded(before["input"]) == encoded(after["input"][: len(before["input"])])
        assert encoded(before["tools"]) == encoded(after["tools"])
    assert len(one["input"]) == 2 and len(two["input"]) == 4
    assert [i.get("role") for i in shortened["input"]] == ["developer", "user", "assistant", "user"]
    assert shortened["reasoning"] == {"effort": "low"} and one["reasoning"] != shortened["reasoning"]
    key = one["prompt_cache_key"]
    assert str(UUID(key)) == key
    assert [h.get("x-codex-turn-state") for h in wire.headers] == [None, SECRET, None, None]
    for body, headers in zip(wire.requests, wire.headers, strict=True):
        assert key == body["prompt_cache_key"] == headers["session-id"] == headers["thread-id"]
        assert "originator" not in headers and "codex" not in headers["user-agent"].lower()
        assert ctx.session_id not in str(body) + str(headers)
    assert SECRET not in caplog.text + repr(ctx.turn_model)
    await wire.call(first, call_context=context("other"))
    assert wire.requests[-1]["prompt_cache_key"] != key


@pytest.mark.parametrize("field", ["session-id", "thread-id", "prompt_cache_key", "x-codex-turn-state"])
async def test_cache_refusal_drops_the_whole_group_once(wire, field):
    ctx = context()
    error = {"param": field, "message": "Unsupported parameter"}
    failures = iter(
        [
            sse({"type": "error", "error": error})
            if field == "thread-id"
            else httpx.Response(422, json={"error": error}),
            sse(done("OK")),
            sse(done("OK")),
        ]
    )
    wire.reply = lambda: next(failures)
    for _ in range(2):
        await wire.call({**PAYLOAD, "model": "ChatGPT/gpt-5.1"}, call_context=ctx)
    assert len(wire.requests) == 3
    assert "prompt_cache_key" in wire.requests[0]
    for i in (1, 2):
        assert "prompt_cache_key" not in wire.requests[i]
        assert not {"session-id", "thread-id", "x-codex-turn-state"} & wire.headers[i].keys()
        assert wire.requests[i]["reasoning"] == wire.requests[0]["reasoning"]


async def test_no_cache_retry_after_output_or_unbounded_echo(wire):
    ctx = context()
    response = sse(done("OK"))
    response.headers["x-codex-turn-state"] = "x" * 4097
    wire.reply = lambda: response
    await wire.call(PAYLOAD, call_context=ctx)
    wire.reply = lambda: sse(delta("partial"), {"type": "error", "param": "prompt_cache_key"})
    with pytest.raises(plan_inference.PlanError):
        await wire.call(PAYLOAD, call_context=ctx)
    assert len(wire.headers) == 2 and "x-codex-turn-state" not in wire.headers[-1]
