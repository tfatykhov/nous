"""Per-session lock of AgentRunner: turns and the end of a session never overlap, and no lock outlives its users.

Real AgentRunner, mocked cognitive layer, no database. Each turn stops in ``cognitive.pre_turn`` (and the end of a
session in ``cognitive.end_session``), which run inside the lock, so a probe there sees how many run at once.
"""

from __future__ import annotations

import asyncio
import gc
import weakref
from collections.abc import Coroutine
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nous.api.runner import AgentRunner
from nous.cognitive.schemas import FrameSelection, TurnContext
from nous.config import Settings

SID = "session-lock-1"


async def settle() -> None:
    """Let every ready task run until it waits on something."""
    for _ in range(25):
        await asyncio.sleep(0)


class Probe:
    """Counts what runs inside the lock; a gate per name keeps it there until opened."""

    def __init__(self) -> None:
        self.running = 0
        self.peak = 0
        self.log: list[str] = []
        self._gates: dict[str, asyncio.Event] = {}
        self.open("end")

    def _gate(self, name: str) -> asyncio.Event:
        return self._gates.setdefault(name, asyncio.Event())

    def open(self, name: str) -> None:
        self._gate(name).set()

    async def inside(self, name: str) -> None:
        self.running += 1
        self.peak = max(self.peak, self.running)
        self.log.append(name)
        try:
            await self._gate(name).wait()
            if name.startswith("boom"):
                raise RuntimeError(name)
        finally:
            self.running -= 1


def _turn_context(blocked: bool = True) -> TurnContext:
    frame = FrameSelection(frame_id="conversation", frame_name="Conversation", confidence=0.9, match_method="keyword")
    # A blocked turn ends right after pre_turn, so the test needs no model call.
    return TurnContext(
        system_prompt="base", frame=frame, censor_blocked=blocked, censor_block_reason="blocked" if blocked else None
    )


@pytest.fixture
def probe() -> Probe:
    return Probe()


@pytest.fixture
def runner(probe: Probe) -> AgentRunner:
    cognitive = AsyncMock()
    context = _turn_context()

    async def pre_turn(agent_id: str, session_id: str, user_message: str, **kwargs: Any) -> TurnContext:
        await probe.inside(user_message)
        return context

    async def end_session(agent_id: str, session_id: str, **kwargs: Any) -> None:
        await probe.inside("end")

    cognitive.pre_turn.side_effect = pre_turn
    cognitive.end_session.side_effect = end_session
    cognitive.session_writes_no_memory = MagicMock(return_value=False)
    r = AgentRunner(cognitive, MagicMock(), MagicMock(), Settings(ANTHROPIC_API_KEY="test-key"))
    r.set_dispatcher(MagicMock())
    r._restore_conversation = AsyncMock(return_value=None)  # type: ignore[method-assign]
    r._delete_conversation_state = AsyncMock(return_value=None)  # type: ignore[method-assign]
    return r


def _turn(runner: AgentRunner, kind: str, message: str, session_id: str = SID) -> Coroutine[Any, Any, Any]:
    async def stream() -> list[Any]:
        return [e async for e in runner.stream_chat(session_id, message)]

    async def run() -> Any:
        return await runner.run_turn(session_id, message)

    return stream() if kind == "stream" else run()


def _start(coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    return asyncio.ensure_future(coro)


async def _drain_by_tasks(agen: Any, sink: list[Any]) -> None:
    """Drive an async generator as event_generator of rest.py does: a new task for each event."""
    while True:
        try:
            sink.append(await asyncio.ensure_future(agen.__anext__()))
        except StopAsyncIteration:
            return


# ---------------------------------------------------------------------------
# Turns and the end of a session never run at the same time
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kinds",
    [
        ("stream", "stream", "stream"),
        ("run", "run", "run"),
        ("stream", "run", "stream"),
        ("run", "stream", "run"),
    ],
)
async def test_turn_after_ended_session_waits_for_the_turn_that_was_already_waiting(runner, probe, kinds):
    first, second, third = kinds
    a = _start(_turn(runner, first, "A"))
    await settle()
    assert probe.log == ["A"]
    ended = _start(runner.end_conversation(SID))
    await settle()
    b = _start(_turn(runner, second, "B"))
    await settle()

    probe.open("A")  # A leaves, the end of the session runs, B takes the lock
    assert await ended is True
    await settle()
    assert probe.log == ["A", "end", "B"]

    c = _start(_turn(runner, third, "C"))  # arrives after the end, while B runs
    await settle()
    assert probe.log == ["A", "end", "B"]
    assert probe.running == 1

    probe.open("B")
    probe.open("C")
    await asyncio.gather(a, b, c)
    assert probe.log == ["A", "end", "B", "C"]
    assert probe.peak == 1


@pytest.mark.asyncio
async def test_two_ends_and_turns_in_a_row_never_overlap(runner, probe):
    tasks = [_start(_turn(runner, "stream", "A"))]
    await settle()
    tasks += [_start(runner.end_conversation(SID)), _start(_turn(runner, "run", "B"))]
    await settle()
    tasks += [_start(runner.end_conversation(SID)), _start(_turn(runner, "stream", "C"))]
    await settle()
    for name in ("A", "B", "C"):
        probe.open(name)
    await asyncio.gather(*tasks)
    assert probe.peak == 1
    assert sorted(probe.log) == ["A", "B", "C", "end", "end"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kinds", [("stream", "stream"), ("run", "run"), ("run", "stream")])
async def test_aborted_end_of_session_keeps_later_turns_in_order(runner, probe, kinds):
    second, third = kinds
    a = _start(_turn(runner, "stream", "A"))
    await settle()
    aborted = _start(runner.end_conversation(SID, abort_if=lambda: True))
    await settle()
    b = _start(_turn(runner, second, "B"))
    await settle()

    probe.open("A")
    assert await aborted is False
    await settle()
    assert probe.log == ["A", "B"]

    c = _start(_turn(runner, third, "C"))
    await settle()
    assert probe.log == ["A", "B"]

    probe.open("B")
    probe.open("C")
    await asyncio.gather(a, b, c)
    assert probe.peak == 1
    assert probe.log == ["A", "B", "C"]
    assert "end" not in probe.log  # the aborted close mutated nothing


# ---------------------------------------------------------------------------
# A paused stream keeps its lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paused_stream_keeps_the_same_lock_for_a_second_turn(runner, probe):
    probe.open("A")
    agen = runner.stream_chat(SID, "A")
    events: list[Any] = []
    events.append(await asyncio.ensure_future(agen.__anext__()))  # the blocked turn's text, then it pauses

    gc.collect()
    ref = weakref.ref(runner._session_locks[SID])
    assert ref() is not None and ref().locked()

    gc.collect()
    second = _start(_turn(runner, "run", "B"))
    await settle()
    gc.collect()
    assert runner._session_locks.get(SID) is ref()  # the waiter found the one lock of the paused turn
    assert "B" not in probe.log and not second.done()

    probe.open("B")
    await _drain_by_tasks(agen, events)
    await second
    assert [e.type for e in events] == ["text", "done"]
    assert probe.peak == 1


@pytest.mark.asyncio
async def test_paused_stream_with_end_and_turn_queued_keeps_order(runner, probe):
    probe.open("A")
    agen = runner.stream_chat(SID, "A")
    events: list[Any] = []
    events.append(await asyncio.ensure_future(agen.__anext__()))
    gc.collect()

    ended = _start(runner.end_conversation(SID))
    await settle()
    gc.collect()
    b = _start(_turn(runner, "stream", "B"))
    await settle()
    gc.collect()

    await _drain_by_tasks(agen, events)  # A is done: the end runs, B takes the lock and stops in it
    assert await ended is True
    await settle()
    assert probe.log == ["A", "end", "B"]

    c = _start(_turn(runner, "run", "C"))
    await settle()
    gc.collect()
    assert probe.log == ["A", "end", "B"]

    probe.open("B")
    probe.open("C")
    await asyncio.gather(b, c)
    assert probe.peak == 1
    assert probe.log == ["A", "end", "B", "C"]


# ---------------------------------------------------------------------------
# Locks of sessions nobody uses are gone
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_locks_of_finished_sessions_are_gone(runner, probe):
    for i in range(30):
        sid = f"s{i}"
        probe.open(f"m{i}")
        await _turn(runner, "stream" if i % 2 else "run", f"m{i}", sid)
        if i % 3 == 0:
            await runner.end_conversation(sid)
    gc.collect()
    assert len(runner._session_locks) == 0


@pytest.mark.asyncio
async def test_lock_is_gone_after_a_turn_that_raised(runner, probe):
    probe.open("boom-run")
    probe.open("boom-stream")
    for kind, message in (("run", "boom-run"), ("stream", "boom-stream")):
        try:
            await _turn(runner, kind, message)
        except RuntimeError:
            pass
        else:
            pytest.fail("the turn should have raised")
    gc.collect()
    assert len(runner._session_locks) == 0


@pytest.mark.asyncio
async def test_lock_is_gone_after_a_turn_cancelled_while_waiting(runner, probe):
    a = _start(_turn(runner, "stream", "A"))
    await settle()
    waiting = [_start(_turn(runner, "run", "B")), _start(_turn(runner, "stream", "C"))]
    await settle()
    for task in waiting:
        task.cancel()
    await asyncio.gather(*waiting, return_exceptions=True)
    gc.collect()
    assert len(runner._session_locks) == 1  # A still holds it

    probe.open("A")
    await a
    del a, waiting, task
    gc.collect()
    assert len(runner._session_locks) == 0
    assert probe.log == ["A"]  # the cancelled turns never ran


@pytest.mark.asyncio
async def test_lock_is_gone_after_a_turn_cancelled_while_running(runner, probe):
    a = _start(_turn(runner, "stream", "A"))
    await settle()
    a.cancel()
    await asyncio.gather(a, return_exceptions=True)
    del a
    gc.collect()
    assert len(runner._session_locks) == 0
    probe.open("B")
    await _turn(runner, "run", "B")  # and the session is usable
    assert probe.peak == 1


# ---------------------------------------------------------------------------
# Platform formatting instructions
# ---------------------------------------------------------------------------

COMPANION = "Output Formatting (companion app)"
TELEGRAM = "Output Formatting (Telegram)"


def _prompt_runner(split: bool) -> AgentRunner:
    settings = Settings(ANTHROPIC_API_KEY="test-key", NOUS_CACHE_SPLIT_SYSTEM_PROMPT=str(split).lower())
    return AgentRunner(MagicMock(), MagicMock(), MagicMock(), settings)


def _prompt_text(split: bool, platform: str | None) -> str:
    context = _turn_context(blocked=False)
    context.sections_by_tier = {"static": "## Identity", "semi_stable": "## Frame", "dynamic": "## Memory"}
    result = _prompt_runner(split)._build_system_prompt(context, platform)
    if split:
        assert isinstance(result, dict)
        return result["dynamic"]  # runner-appended sections go to the dynamic tier
    assert isinstance(result, str)
    return result


@pytest.mark.parametrize("split", [True, False], ids=["tiers", "flat"])
@pytest.mark.parametrize(
    ("platform", "present", "absent"),
    [
        ("companion", COMPANION, TELEGRAM),
        ("telegram", TELEGRAM, COMPANION),
        (None, None, None),
        ("web", None, None),
        (["telegram"], None, None),  # a caller's body can hold anything
    ],
)
def test_platform_formatting_instructions(split, platform, present, absent):
    text = _prompt_text(split, platform)
    if present is None:
        assert COMPANION not in text and TELEGRAM not in text
    else:
        assert present in text
        assert absent not in text
    assert "## Memory" in text or not split  # the cognitive sections stay


def test_quick_questions_are_reserved_for_decisions_in_the_app_and_optional_in_telegram():
    app = _prompt_text(True, "companion")
    assert "only when you cannot go on without the owner's decision" in app
    assert "Otherwise ask in words." in app
    telegram = _prompt_text(True, "telegram")
    assert "When available, ask_with_card returns the lines to send." in telegram
    assert "Use ask_with_card" not in telegram


def test_companion_instructions_are_the_same_text_in_both_ways_of_building():
    tiers = _prompt_text(True, "companion")
    flat = _prompt_text(False, "companion")
    block = AgentRunner._COMPANION_FORMAT_INSTRUCTIONS
    assert block in tiers and block in flat


@pytest.mark.parametrize("split", [True, False])
def test_sendable_drafts_get_their_own_plain_text_blocks_in_chat(split):
    for platform in ("companion", "telegram"):
        prompt = _prompt_text(split, platform)
        assert "own ```text block without Markdown" in prompt
        assert "quotes only for someone else's words" in prompt
        assert "lists inside lists, quotes" not in prompt
    for platform in (None, "web"):
        assert "own ```text block" not in _prompt_text(split, platform)
