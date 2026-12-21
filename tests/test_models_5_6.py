"""Claude Opus 5.6 and Sonnet 5.6: thinking sent back only after an unchanged prefix, a strict reply that never matched
its schema, and the model tables."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from nous import worker_options
from nous.api import thinking_prefix
from nous.api.model_caps import checks_thinking_prefix, default_effort
from nous.api.runner import SCHEMA_ENFORCEMENT_FAILED, AgentRunner, ApiResponse
from nous.goals import review
from nous.handlers import KNOWN_TO_REJECT_FORCED_TOOL_CHOICE, UnusableToolReply, _tool_input
from nous.observability.model_calls import CallContext

THINK = {"type": "thinking", "thinking": "", "signature": "sig"}
CALL = {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}


def _payload(messages: list[dict[str, Any]], system: Any = "You are Nous.") -> dict[str, Any]:
    return {"model": "claude-opus-5-6", "system": system, "tools": [{"name": "read_file"}], "messages": messages}


def _result(text: str) -> dict[str, Any]:
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": text}]}


@pytest.fixture(autouse=True)
def _no_requests_sent(monkeypatch):
    monkeypatch.setattr(thinking_prefix, "_sent", type(thinking_prefix._sent)())


def test_thinking_after_a_prefix_that_was_sent_goes_back_and_after_a_changed_one_does_not():
    ask = {"role": "user", "content": "Read a."}
    first = _payload([ask])
    assert thinking_prefix.bind(first) is first  # nothing to leave out; its prefix is recorded
    reply = {"role": "assistant", "content": [THINK, CALL]}
    second = _payload([ask, reply, _result("x" * 5000)])
    assert thinking_prefix.bind(second) is second  # the reply's prefix is the first request's
    reply2 = {"role": "assistant", "content": [THINK, {**CALL, "id": "t2"}]}
    third = _payload([ask, reply, _result("x" * 5000), reply2, _result("y")])
    assert thinking_prefix.bind(third) is third
    # mutant: sent as it was. Pruning shortened the first result, so reply2's prefix changed: a documented 400 on 5.6
    pruned = _payload([ask, reply, _result("x…"), reply2, _result("y")])
    sent = thinking_prefix.bind(pruned)
    assert sent["messages"][1] == reply and sent["messages"][3]["content"] == [{**CALL, "id": "t2"}]
    assert reply2["content"][0] is THINK and pruned["messages"][3] is reply2  # nothing of the caller's changed
    # A reply made after the change was made from what was sent: its thinking goes back, the stale one stays out.
    reply3 = {"role": "assistant", "content": [THINK, {**CALL, "id": "t3"}]}
    later = thinking_prefix.bind(_payload([*pruned["messages"], reply3, _result("z")]))
    assert later["messages"][3]["content"] == [{**CALL, "id": "t2"}] and later["messages"][5] == reply3


def test_a_changed_system_prompt_leaves_out_all_earlier_thinking_and_cache_marks_do_not_count():
    ask = {"role": "user", "content": [{"type": "text", "text": "Hi", "cache_control": {"type": "ephemeral"}}]}
    thinking_prefix.bind(_payload([ask], system=[{"type": "text", "text": "S"}]))
    reply = {"role": "assistant", "content": [THINK, CALL]}
    marked = _payload(
        [{"role": "user", "content": [{"text": "Hi", "type": "text"}]}, reply, _result("r")],
        system=[{"type": "text", "text": "S", "cache_control": {"type": "ephemeral"}}],
    )
    assert thinking_prefix.bind(marked) is marked
    warned = _payload([ask, reply, _result("r")], system=[{"type": "text", "text": "S\n\nStop soon."}])
    assert thinking_prefix.bind(warned)["messages"][1]["content"] == [CALL]


class _Api:
    supports_call_context = True

    def __init__(self, *responses: ApiResponse) -> None:
        self.responses, self.sent, self.contexts = list(responses), [], []

    async def call(self, payload: dict[str, Any], *, call_context: CallContext | None = None) -> ApiResponse:
        self.sent.append(payload)
        self.contexts.append(call_context)
        return self.responses.pop(0)


def _runner(api: _Api, context: CallContext | None = None) -> AgentRunner:
    runner = AgentRunner.__new__(AgentRunner)
    runner._api = api
    runner._settings = SimpleNamespace(api_background_streaming_enabled=True)
    runner._build_api_payload_and_context = lambda *a, **k: ({"model": "claude-sonnet-5-6"}, context)
    return runner


def _usage(tokens: int, **more: Any) -> dict[str, Any]:
    """As the API sends it: counts beside an object and a word."""
    return {
        "input_tokens": tokens,
        "cache_creation": {"ephemeral_5m_input_tokens": 1},
        "service_tier": "standard",
        **more,
    }


async def test_a_reply_that_never_matched_its_schema_is_sent_again_and_its_calls_never_run():
    failed = ApiResponse(content=[CALL], stop_reason=SCHEMA_ENFORCEMENT_FAILED, usage=_usage(10, output_tokens=3))
    good = ApiResponse(content=[CALL], stop_reason="tool_use", usage=_usage(12))
    api, context = _Api(failed, good), CallContext(call_id=uuid4())
    got = await _runner(api, context)._call_api("s", [])
    assert api.sent[0] is api.sent[1] and got.content == [CALL]
    assert got.usage == _usage(22, output_tokens=3)  # mutant: every value added, a TypeError on cache_creation
    # mutant: one id for both requests, so the second's row (its cost) is refused as a duplicate
    assert [c.call_id for c in api.contexts] == [context.call_id, None]
    api = _Api(failed, ApiResponse(content=[THINK, CALL], stop_reason=SCHEMA_ENFORCEMENT_FAILED, usage=None))
    got = await _runner(api)._call_api("s", [])
    assert got.stop_reason == SCHEMA_ENFORCEMENT_FAILED and got.content == []  # mutant: the call runs
    assert got.usage == failed.usage and api.responses == []


def test_a_structured_background_reply_that_never_matched_is_no_answer():
    payload = {"tools": [{"name": "answer", "input_schema": {"required": ["x"]}, "strict": True}]}
    reply = SimpleNamespace(stop_reason=SCHEMA_ENFORCEMENT_FAILED, content=[{**CALL, "input": {"x": "par"}}])
    with pytest.raises(UnusableToolReply):
        _tool_input(reply, payload)


def test_the_5_6_models_in_the_tables():
    assert default_effort("claude-sonnet-5-6") == default_effort("claude-opus-5-6") == "medium"
    assert default_effort("claude-sonnet-5-5") == "high"
    assert {"claude-opus-5-6", "claude-sonnet-5-6"} <= KNOWN_TO_REJECT_FORCED_TOOL_CHOICE
    assert (review.SMALL_MODEL, review.LARGE_MODEL) == ("claude-sonnet-5-6", "claude-opus-5-6")
    assert set(worker_options.MODEL_TIERS) <= set(worker_options.MODEL_NOTES)  # an owner's 5.5 list is still shown
    assert checks_thinking_prefix("claude-opus-5-6") and checks_thinking_prefix("claude-sonnet-5-6")
    assert not checks_thinking_prefix("claude-opus-5-5") and not checks_thinking_prefix("claude-opus-5-60")


@pytest.mark.parametrize("generation", ["5-5", "5-6"])
def test_an_owners_list_of_either_generation_keeps_its_tiers(generation):
    # mutant: the tiers name 5.6 only, and a list of 5.5 models gets Haiku for hard work
    listed = ("claude-haiku-5-5", f"claude-sonnet-{generation}", f"claude-opus-{generation}")
    settings = SimpleNamespace(worker_models=listed, background_model="claude-haiku-4-5", model="claude-sonnet-4-6")
    picks = [worker_options.model_for(settings, d) for d in ("simple", "standard", "hard")]
    assert picks == list(listed)
    assert worker_options.retry_model(settings, listed[1], listed[1]) == (listed[2], "escalated")
