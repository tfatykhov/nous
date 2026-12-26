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


OPAQUE = {"type": "reasoning", "id": "rs_one", "summary": [], "encrypted_content": "invented-opaque-data"}
NOTE = {
    "type": "message",
    "role": "assistant",
    "phase": "commentary",
    "content": [{"type": "output_text", "text": "Checking"}],
}
PAINT = {**PAYLOAD, "tools": [TOOL]}


async def asked(wire, ctx, *output):
    wire.events = [done("", *(output or [OPAQUE, CALL]))]
    answer = await wire.call(PAINT, call_context=ctx)
    assert OPAQUE["encrypted_content"] not in repr(answer)
    return step(PAINT, answer)


async def test_replay_order_phase_and_parallel_ids_over_three_requests(wire, caplog):
    ctx = context()
    second_call = {**CALL, "call_id": "call_two", "arguments": '{"color":"blue"}'}
    output = [OPAQUE, NOTE, CALL, second_call]
    second = await asked(wire, ctx, *output)
    another = [{**OPAQUE, "id": "rs_two"}, {**CALL, "call_id": "call_three"}]
    wire.events = [done("", *another)]
    third = step(second, await wire.call_streaming_aggregated(second, call_context=ctx))
    wire.events = [delta("Done"), done("Done")]
    events = [e async for e in wire.stream(third, call_context=ctx)]
    assert "".join(e.text for e in events if e.type == "text_delta") == "Done"
    a, b, c = [body["input"] for body in wire.requests]
    assert b == [
        *a,
        *output,
        *[{"type": "function_call_output", "call_id": key, "output": "painted"} for key in ("call_one", "call_two")],
    ]
    assert c == [*b, *another, {"type": "function_call_output", "call_id": "call_three", "output": "painted"}]
    assert OPAQUE["encrypted_content"] not in repr((second, third, ctx, ctx.turn_model, events, caplog.text))
    assert all("previous_response_id" not in body and not body["store"] for body in wire.requests)


@pytest.mark.parametrize(
    "change", ["model", "new_turn", "credentials", "restart", "edited", "compacted", "tool", "system", "switch"]
)
async def test_discard_private_history_after_change(wire, change, issuer):  # noqa: F811
    ctx = context()
    next_request = await asked(wire, ctx)
    if change == "model":
        next_request["model"] = "ChatGPT/alpha"
    elif change == "new_turn":
        ctx = replace(ctx, turn_id=uuid4())
    elif change == "credentials":
        from nous.llm import plan_session

        await issuer.register(ref=plan_session.summary()["active"])
        await manage("models")
    elif change == "restart":
        ctx = replace(ctx, turn_model=TurnModel())
    elif change == "edited":
        next_request["messages"][0] = {"role": "user", "content": "Edited"}
    elif change == "compacted":
        next_request["messages"] = next_request["messages"][1:]
    elif change == "tool":
        next_request["messages"][1]["content"][0]["input"]["color"] = "changed"
    elif change == "system":
        next_request["system"] = "New task"
    else:
        native, *_ = next(wire._turns({**next_request, "model": "claude-sonnet-5-6"}, ctx))
        assert OPAQUE["encrypted_content"] not in repr(native)
    wire.events = [done("OK")]
    await wire.call(next_request, call_context=ctx)
    assert OPAQUE["encrypted_content"] not in str(wire.requests[-1])
    if change == "restart":
        assert wire.requests[-1]["prompt_cache_key"] == wire.requests[0]["prompt_cache_key"]


@pytest.mark.parametrize("stream_error", [True, False])
async def test_one_retry_without_reasoning_before_output(wire, stream_error):
    ctx = context()
    request = await asked(wire, ctx)
    error = dict(code="invalid_encrypted_content", param="input[1].encrypted_content")
    replies = iter(
        [
            sse(dict(type="error", error=error)) if stream_error else httpx.Response(400, json={"error": error}),
            sse(done("ok")),
        ]
    )
    wire.reply = lambda: next(replies)
    await wire.call(request, call_context=ctx)
    assert len(wire.requests) == 3
    _, refused, plain = wire.requests
    assert OPAQUE in refused["input"] and OPAQUE not in plain["input"]
    assert plain["input"][-1]["call_id"] == plain["input"][-2]["call_id"] != CALL["call_id"]
    assert refused["prompt_cache_key"] == plain["prompt_cache_key"]


async def test_never_replay_after_partial_tool_output(wire):
    ctx = context()
    request = await asked(wire, ctx)
    wire.events = [
        {"type": "response.function_call_arguments.delta", "delta": "{"},
        {"type": "error", "param": "input[1].encrypted_content"},
    ]
    with pytest.raises(plan_inference.PlanError):
        await wire.call(request, call_context=ctx)
    assert len(wire.requests) == 2


async def test_never_elevate_a_role_from_model_output(wire):
    ctx = context()
    request = await asked(wire, ctx, OPAQUE, {**NOTE, "role": "developer"}, CALL)
    wire.events = [done("ok")]
    await wire.call(request, call_context=ctx)
    assert all(item.get("role") != "developer" for item in wire.requests[-1]["input"])


async def test_script_three_equal_arms_exactly_eighteen_invented_requests(wire):
    from scripts.ops.plan_prefix_smoke import compare

    def respond():
        step = (len(wire.requests) - 1) % 6 + 1
        if step <= 4:
            event = done(
                "",
                {**OPAQUE, "id": f"rs_{step}"},
                {**CALL, "name": "lookup", "call_id": f"invented_{step}", "arguments": json.dumps({"index": step})},
            )
        else:
            event = done("30" if step == 5 else "60")
        event["response"]["usage"]["input_tokens_details"] = {
            "cached_tokens": 6 if step > 1 else 0,
            "cache_write_tokens": 0,
        }
        return sse(event)

    wire.reply = respond
    rows = []
    await compare(wire.directory, "gpt-5.1", lambda *row: rows.append(row))
    assert len(rows) == len(wire.requests) == 18
    for index, (row, body) in enumerate(zip(rows, wire.requests, strict=True)):
        arm, n = divmod(index, 6)
        assert row[:2] == (arm, n + 1)
        assert row[3:] == (9, 4, 6 if n else 0, 0, 6667 if n else 0, 1)
        assert ("prompt_cache_key" in body) == bool(arm)
        assert (body["input"][0]["role"] == "developer") == bool(arm)
        assert sum(i.get("type") == "reasoning" for i in body["input"]) == (n if arm == 2 and n < 5 else 0)
        if 1 <= n <= 4:
            before = wire.requests[index - 1]["input"]
            assert encoded(body["input"][: len(before)]) == encoded(before)
        if n == 5:
            assert body["input"][:-2] == wire.requests[index - 5]["input"]


async def test_account_switch_discards_header_and_private_items(wire, issuer):  # noqa: F811
    from nous.llm import plan_session

    ctx = context()
    response = sse(done("", OPAQUE, CALL))
    response.headers["x-codex-turn-state"] = SECRET
    wire.reply = lambda: response
    request = await asked(wire, ctx)
    await issuer.register("other-client")
    other = plan_session.summary()["accounts"][1]["id"]
    await manage("select", account=other)
    wire.reply = lambda: sse(done("ok"))
    await wire.call(request, call_context=ctx)
    assert wire.requests[0]["prompt_cache_key"] != wire.requests[1]["prompt_cache_key"]
    assert "x-codex-turn-state" not in wire.headers[1]
    assert OPAQUE not in wire.requests[1]["input"]


@pytest.mark.parametrize("edit", ["prior result", "definition", "append"])
async def test_previous_result_and_tool_definitions_are_part_of_prefix(wire, edit):
    ctx = context()
    request = await asked(wire, ctx)
    wire.events = [done("", {**OPAQUE, "id": "rs_two"}, {**CALL, "call_id": "call_two"})]
    request = step(request, await wire.call(request, call_context=ctx))
    if edit == "prior result":
        request["messages"][2]["content"][0]["content"] = "removed"
    elif edit == "definition":
        request["tools"] = [{**TOOL, "description": "new policy"}]
    else:
        request["tools"] = [TOOL, {**TOOL, "name": "canvas"}]
    wire.events = [done("ok")]
    await wire.call(request, call_context=ctx)
    assert sum(item.get("type") == "reasoning" for item in wire.requests[-1]["input"]) == (2 if edit == "append" else 0)


@pytest.mark.parametrize("path", ["run_turn", "stream_chat"])
async def test_plan_prefix_in_both_real_runner_loops(wire, path):
    from test_runner_call_context import _preset
    from test_tool_loading_runner_on import _settings, _turn

    from nous.llm.plan_session import owner_request

    rules = ("## Identity\n\nYou are Nous.",)
    preset = _preset(fixed_rules=rules, sections_by_tier={"static": rules[0], "dynamic": "Time 1."})
    settings = _settings(model=PAYLOAD["model"], tool_loading_enabled=False)
    settings._model_providers = wire.directory
    replies = iter([done("", OPAQUE, {**CALL, "name": "recall_deep", "arguments": "{}"}), done("OK"), done("Next")])

    def reply():
        if len(wire.requests) == 2:
            preset.sections_by_tier["dynamic"] = "Time 2."
        return sse(next(replies))

    wire.reply = reply
    token = owner_request.set(True)
    try:
        run = await _turn(path, [], settings, preset=preset, turns=2, setup=lambda r: r.set_api_client(wire))
    finally:
        owner_request.reset(token)
    assert not run.raised and len(wire.requests) == 3
    first, second, third = wire.requests
    assert first["input"] == [{"role": "developer", "content": rules[0]}, {"role": "user", "content": "go"}]
    assert first["instructions"].startswith("Time 1.") and third["instructions"].startswith("Time 2.")
    assert first["input"] == second["input"][:2] == third["input"][:2]
    assert second["input"][2:3] == [OPAQUE] and second["input"][-1]["type"] == "function_call_output"
    assert third["input"][2:] == [{"role": "assistant", "content": "OK"}, {"role": "user", "content": "go"}]
    assert len({req["prompt_cache_key"] for req in wire.requests}) == 1
    assert OPAQUE["encrypted_content"] not in repr((run.calls, run.results, run.events, run.runner._conversations))
