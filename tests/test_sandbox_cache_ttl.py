"""A sandbox run's requests carry a one-hour prompt cache on every breakpoint; every other run's are as before."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from nous import team_task
from nous.api.execution_context import AUTHORITY_INTERNAL, ExecutionContext
from nous.api.runner import AgentRunner
from nous.cognitive.execution_ledger import ExecutionLedger
from nous.observability.model_calls import CallContext
from tests.test_box_tools import member
from tests.test_status_line_loop import SESSION, FakeApi, _conversation, _reply, _runner, _tool_round

ROOT = uuid.uuid4()
FIVE_MINUTES = {"type": "ephemeral"}
ONE_HOUR = {"type": "ephemeral", "ttl": "1h"}


def _marks(node: Any) -> list[Any]:
    if isinstance(node, dict):
        own = [node["cache_control"]] if "cache_control" in node else []
        return own + [m for v in node.values() for m in _marks(v)]
    if isinstance(node, list):
        return [m for v in node for m in _marks(v)]
    return []


def _sandbox() -> ExecutionContext:
    return ExecutionContext(
        kind="subtask",
        session_id=SESSION,
        worker_tools=frozenset({"box_keep", "box_run"}),
        solo_box=team_task.SoloBox(uuid.uuid4(), ROOT),
        intention_id=ROOT,
        root_intention_id=ROOT,
        authority=AUTHORITY_INTERNAL,
    )


async def _payloads(context: ExecutionContext) -> list[dict[str, Any]]:
    """Two tool rounds, then the call limit's closing call without tools: each kind of request of the loop."""
    runner = _runner(on=False)
    api = FakeApi([_tool_round(1), _tool_round(2), _reply()])
    runner._api = api
    await runner._tool_loop(
        system_prompt="sys",
        conversation=_conversation(),
        frame_id="task",
        session_id=SESSION,
        max_tool_calls=2,
        ledger=ExecutionLedger(session_id=SESSION),
        context=context,
    )
    assert len(api.payloads) == 3
    return api.payloads


async def test_a_sandbox_runs_requests_have_one_hour_on_every_breakpoint():
    payloads = await _payloads(_sandbox())
    assert all(_marks(p) and all(m == ONE_HOUR for m in _marks(p)) for p in payloads)


async def test_any_other_runs_requests_keep_the_five_minutes():
    payloads = await _payloads(ExecutionContext(kind="subtask", session_id=SESSION))
    assert all(_marks(p) and all(m == FIVE_MINUTES for m in _marks(p)) for p in payloads)


@pytest.mark.parametrize(("tools", "ttl"), [(("box_run", "write_file"), "1h"), (("web_search", "write_file"), None)])
def test_a_team_member_has_the_hour_only_with_a_tool_of_the_sandbox(tools, ttl):
    call_context = AgentRunner._call_context(
        member(tools), purpose="task", session_id=SESSION, turn_id=None, turn_number=None, frame_id="task"
    )
    assert call_context.cache_ttl == ttl


@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize("content", ["hello", [{"type": "text", "text": "hello"}]])
def test_the_payload_without_a_ttl_is_byte_identical_and_with_one_every_mark_has_it(split, content):
    runner = _runner(on=False, NOUS_CACHE_SPLIT_SYSTEM_PROMPT=split)
    system: str | dict[str, str] = {"static": "a", "semi_stable": "b", "dynamic": "c"} if split else "sys"
    messages = [{"role": "user", "content": content}]

    def build(call_context: CallContext | None) -> dict[str, Any]:
        return runner._build_api_payload_and_context(system, messages, call_context=call_context)[0]

    assert json.dumps(build(CallContext())) == json.dumps(build(None))
    marks = _marks(build(CallContext(cache_ttl="1h")))
    assert len(marks) == (4 if split else 3) and all(m == ONE_HOUR for m in marks)
