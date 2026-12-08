"""F111 PR A: the promise gate at both terminal points, the commit tool in every context, and /drop (spec D.7 items
6 shadow and warn, 7, 10, 11, 15 /drop, 16).

The runner runs with a fake model (``_call_api_stream`` for stream_chat, ``_tool_loop`` for run_turn), the real
dispatcher, authorization and claim verifier, and an in-memory ledger store with the real store's validation
(``test_promise_gate.FakeStore``). The /drop route test runs against Postgres (migration 107).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from starlette.applications import Starlette
from test_f099_phase2d_bot import _bot, _message, _sent
from test_promise_gate import REAL_RESULTS, FakeStore

from nous.api import runner as runner_module
from nous.api.anthropic_client import StreamEvent
from nous.api.commitment_routes import build_commitment_routes
from nous.api.execution_context import ExecutionContext
from nous.api.runner import AgentRunner
from nous.api.tools import ToolDispatcher, register_commit_tool
from nous.cognitive.promise_gate import PromiseGate
from nous.cognitive.schemas import Assessment, FrameSelection, ToolResult, TurnContext
from nous.config import Settings

FIXTURES = Path(__file__).parent / "fixtures" / "promise_gate"
OWNER_SECRET = "owner-only-test-value"
OWNER_HEADERS = {"X-Nous-Owner-Secret": OWNER_SECRET}


def _route_settings(agent: str, secret: str | None = OWNER_SECRET) -> SimpleNamespace:
    digest = hashlib.sha256(secret.encode()).hexdigest() if secret else ""
    return SimpleNamespace(agent_id=agent, owner_route_secret_sha256=digest)


NOV10 = json.loads((FIXTURES / "nov10_hero.json").read_text(encoding="utf-8"))
OCT08 = json.loads((FIXTURES / "oct08_items_1_3.json").read_text(encoding="utf-8"))


def _turn_context() -> TurnContext:
    return TurnContext(
        system_prompt="You are Nous.",
        frame=FrameSelection(
            frame_id="conversation", frame_name="Conversation", confidence=0.9, match_method="default"
        ),
        decision_id=None,
        active_censors=[],
        context_token_estimate=100,
    )


class _Cognitive:
    """Records what post_turn was handed: the text the episode and the turn's memory are built from."""

    def __init__(self) -> None:
        self.post_turn_texts: list[str] = []
        self.post_turn_errors: list[str | None] = []

    async def pre_turn(self, agent_id, session_id, user_input, **kwargs):
        return _turn_context()

    async def post_turn(self, agent_id, session_id, turn_result, turn_context, **kwargs):
        self.post_turn_texts.append(turn_result.response_text)
        self.post_turn_errors.append(turn_result.error)
        return Assessment(actual=turn_result.response_text[:200])

    async def end_session(self, *args, **kwargs):
        return None

    def get_active_episode_id(self, session_id):
        return None


class _Stub:
    async def close(self):
        pass


def _text(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}]}


def _dispatcher(store: FakeStore) -> ToolDispatcher:
    """read_file, recall_deep, record_decision and dag_create answer with their real success shapes; commit is the
    real tool over the fake store."""
    d = ToolDispatcher()
    schema = {"type": "object", "properties": {}}

    async def read_file(**_):
        return _text(NOV10["tool_results"][0]["result"])

    async def recall_deep(**_):
        return _text("1 memory found.")

    async def record_decision(**_):
        return _text("Decision recorded: 192d0e7d")

    async def dag_create(**_):
        return _text(OCT08["dag_create_result"]["result"])

    async def schedule_task(**_):
        return _text(REAL_RESULTS["schedule_task"][0])

    for name, fn in [
        ("read_file", read_file),
        ("recall_deep", recall_deep),
        ("record_decision", record_decision),
        ("dag_create", dag_create),
        ("schedule_task", schedule_task),
    ]:
        d.register(name, fn, schema)
    register_commit_tool(d, store)
    return d


def _settings(mode: str) -> Settings:
    return Settings(
        _env_file=None,
        ANTHROPIC_API_KEY="test-key",
        agent_id="test-agent",
        promise_gate_mode=mode,
        promise_gate_default_due_minutes=60,  # the footers below read "in 60 min"
        action_gating_enabled=False,
    )


def _runner(mode: str, store: FakeStore, segments: list[list[StreamEvent]] | None = None, *, gate=True):
    cognitive = _Cognitive()
    settings = _settings(mode)
    runner = AgentRunner(cognitive, _Stub(), _Stub(), settings)
    runner.set_dispatcher(_dispatcher(store))
    if gate:
        runner.set_promise_gate(PromiseGate(store, settings))
    calls = iter(segments or [])

    async def fake_stream(*args, **kwargs):
        for event in next(calls):
            yield event

    runner._call_api_stream = MagicMock(side_effect=fake_stream)
    return runner, cognitive


def _tool_segment(*calls: tuple[str, dict]) -> list[StreamEvent]:
    events: list[StreamEvent] = []
    for i, (name, args) in enumerate(calls):
        events += [
            StreamEvent(type="tool_start", tool_id=f"t{i}", tool_name=name, block_index=i),
            StreamEvent(type="tool_input_delta", text=json.dumps(args), block_index=i),
            StreamEvent(type="block_stop", block_index=i),
        ]
    return [*events, StreamEvent(type="done", stop_reason="tool_use")]


def _reply_segment(text: str) -> list[StreamEvent]:
    return [StreamEvent(type="text_delta", text=text), StreamEvent(type="done", stop_reason="end_turn")]


async def _stream(runner: AgentRunner, session_id: str, message: str = "go") -> str:
    out = []
    try:
        async for event in runner.stream_chat(session_id, message):
            if event.type == "text_delta":
                out.append(event.text)
    finally:
        await runner.close()
    return "".join(out)


def _stored_reply(runner: AgentRunner, session_id: str) -> str:
    return runner._conversations[session_id].messages[-1].content


NOV10_READS = _tool_segment(("read_file", {"path": "site/index.html"}), ("recall_deep", {"query": "hero"}))


# ---- 6. the Nov 10 replay: shadow and warn, both paths -------------------------------------------------------------


async def test_nov10_stream_shadow_records_a_row_and_changes_nothing_visible():
    store = FakeStore()
    runner, cognitive = _runner("shadow", store, [NOV10_READS, _reply_segment(NOV10["reply"])])
    shown = await _stream(runner, "s-nov10-shadow", NOV10["user_message"])
    assert shown == NOV10["reply"]
    [row] = store.rows.values()
    assert row.consent == "silence" and row.status == "open" and row.detected_by == "gate"
    assert row.source_kind == "chat_stream" and row.kind == "action"
    assert "origin_decision_id" not in store.calls[0]  # the gate never links a decision
    [log] = store.logs
    assert (log["path"], log["mode"], log["outcome"]) == ("stream", "shadow", "clean")
    assert (log["detected"], log["backed"], log["unbacked"]) == (1, 0, 1)


async def test_nov10_stream_warn_shows_one_footer_and_stores_none_of_it():
    store = FakeStore()
    runner, cognitive = _runner("warn", store, [NOV10_READS, _reply_segment(NOV10["reply"])])
    shown = await _stream(runner, "s-nov10-warn", NOV10["user_message"])
    [row] = store.rows.values()
    assert shown.startswith(NOV10["reply"]) and shown != NOV10["reply"]
    footer = shown[len(NOV10["reply"]) :].strip()
    assert footer.count("\n") == 0 and row.label in footer and "due in 60 min" in footer
    assert store.logs[0]["outcome"] == "footer"
    # Item 16: neither the conversation, nor post_turn (the episode), nor the claim check saw the footer.
    assert _stored_reply(runner, "s-nov10-warn") == NOV10["reply"]
    assert cognitive.post_turn_texts == [NOV10["reply"]]


async def test_nov10_run_turn_warn_returns_the_footer_and_stores_none_of_it():
    store = FakeStore()
    runner, cognitive = _runner("warn", store)
    results = [ToolResult(**r) for r in NOV10["tool_results"]]
    runner._tool_loop = AsyncMock(return_value=(NOV10["reply"], results, {"input_tokens": 1, "output_tokens": 1}, []))
    try:
        text, _ctx, _usage = await runner.run_turn("s-nov10-rt", NOV10["user_message"])
    finally:
        await runner.close()
    [row] = store.rows.values()
    assert text.startswith(NOV10["reply"]) and row.label in text[len(NOV10["reply"]) :]
    assert row.source_kind == "chat_turn" and store.logs[0]["path"] == "run_turn"
    assert _stored_reply(runner, "s-nov10-rt") == NOV10["reply"]
    assert cognitive.post_turn_texts == [NOV10["reply"]]


async def test_enforce_is_handled_as_warn_in_pr_a(caplog):
    store = FakeStore()
    runner, _ = _runner("enforce", store, [_reply_segment(NOV10["reply"])])
    with caplog.at_level(logging.INFO, logger="nous.cognitive.promise_gate"):
        shown = await _stream(runner, "s-enforce")
    assert shown != NOV10["reply"] and len(store.rows) == 1 and store.logs[0]["outcome"] == "footer"
    assert runner._call_api_stream.call_count == 1  # no re-entry
    assert "handled as warn" in caplog.text


async def test_mode_off_and_no_gate_do_nothing():
    for runner, store in [
        _runner("off", s := FakeStore(), [_reply_segment(NOV10["reply"])])[:1] + (s,),
        _runner("warn", s2 := FakeStore(), [_reply_segment(NOV10["reply"])], gate=False)[:1] + (s2,),
    ]:
        assert await _stream(runner, f"s-off-{uuid.uuid4().hex[:6]}") == NOV10["reply"]
        assert store.rows == {} and store.logs == []


async def test_an_awaiting_user_promise_is_recorded_without_a_footer():
    store = FakeStore()
    runner, _ = _runner("warn", store, [_reply_segment("Done with the review. I'll merge it once you confirm.")])
    shown = await _stream(runner, "s-await")
    [row] = store.rows.values()
    assert row.kind == "awaiting_user" and "C-" not in shown and store.logs[0]["outcome"] == "clean"


async def test_a_mixed_reply_names_only_the_action_row():
    store = FakeStore()
    reply = "I'll merge it once you confirm. I'll check back tomorrow."
    runner, _ = _runner("warn", store, [_reply_segment(reply)])
    shown = await _stream(runner, "s-mixed")
    footer = shown[len(reply) :]
    assert len(store.rows) == 2 and "C-0002" in footer and "C-0001" not in footer


async def test_nov10_run_turn_shadow_returns_the_reply_unchanged():
    store = FakeStore()
    runner, _ = _runner("shadow", store)
    results = [ToolResult(**r) for r in NOV10["tool_results"]]
    runner._tool_loop = AsyncMock(return_value=(NOV10["reply"], results, {"input_tokens": 1, "output_tokens": 1}, []))
    try:
        text, _ctx, _usage = await runner.run_turn("s-nov10-rt-shadow", NOV10["user_message"])
    finally:
        await runner.close()
    [row] = store.rows.values()
    assert text == NOV10["reply"] and row.consent == "silence" and store.logs[0]["outcome"] == "clean"


async def test_a_far_promise_is_clamped_not_lost():
    store = FakeStore()
    runner, _ = _runner(
        "warn", store, [_reply_segment("I'll revisit the pricing in 20 weeks. I'll check back tomorrow.")]
    )
    await _stream(runner, "s-far")
    assert len(store.rows) == 2 and store.logs[0]["outcome"] == "footer"


async def test_a_clean_turn_still_logs_the_denominator():
    store = FakeStore()
    runner, _ = _runner("warn", store, [_reply_segment("Here is the summary you asked for.")])
    await _stream(runner, "s-clean")
    assert store.rows == {} and store.logs[0]["outcome"] == "clean" and store.logs[0]["detected"] == 0


# ---- 7. the Oct 8 replay ----------------------------------------------------------------------------------------


async def test_oct08_record_decision_does_not_back_the_promise():
    store = FakeStore()
    tools = _tool_segment(("record_decision", {"description": "NOW list"}), ("recall_deep", {"query": "NOW list"}))
    runner, _ = _runner("warn", store, [tools, _reply_segment(OCT08["reply"])])
    await _stream(runner, "s-oct08")
    assert (store.logs[0]["backed"], store.logs[0]["unbacked"]) == (0, 1) and len(store.rows) == 1


async def test_oct08_a_dag_create_in_the_same_turn_backs_it():
    store = FakeStore()
    tools = _tool_segment(("record_decision", {"description": "NOW list"}), ("dag_create", {"name": "items 1-3"}))
    runner, _ = _runner("warn", store, [tools, _reply_segment(OCT08["reply"])])
    shown = await _stream(runner, "s-oct08-dag")
    assert shown == OCT08["reply"] and store.rows == {}
    assert (store.logs[0]["backed"], store.logs[0]["unbacked"], store.logs[0]["outcome"]) == (1, 0, "clean")


async def test_oct08_three_commit_calls_back_it():
    store = FakeStore()
    tools = _tool_segment(
        *(("commit", {"what": r["arguments"]["what"], "due": "in 6 hours"}) for r in OCT08["commit_results"])
    )
    runner, _ = _runner("warn", store, [tools, _reply_segment(OCT08["reply"])])
    shown = await _stream(runner, "s-oct08-commit")
    assert shown == OCT08["reply"]
    assert {r.detected_by for r in store.rows.values()} == {"tool"} and len(store.rows) == 3  # no gate row
    assert (store.logs[0]["backed"], store.logs[0]["unbacked"]) == (1, 0)


async def test_oct08_retrospective_reply_is_clean():
    store = FakeStore()
    runner, _ = _runner("warn", store, [_reply_segment(OCT08["retrospective_reply"])])
    await _stream(runner, "s-oct08-retro")
    assert store.rows == {} and store.logs[0]["detected"] == 0


# ---- 10. fail-open ----------------------------------------------------------------------------------------------


class _BrokenStore(FakeStore):
    async def record_gate_turn(self, rows, log):
        raise RuntimeError("database is down")


class _SlowStore(FakeStore):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.finished = asyncio.Event()

    async def record_gate_turn(self, rows, log):
        self.started.set()
        await asyncio.sleep(0.3)
        written = await super().record_gate_turn(rows, log)
        self.finished.set()
        return written


async def test_a_gate_that_raises_leaves_the_stream_reply_unchanged(caplog):
    store = _BrokenStore()
    runner, cognitive = _runner("warn", store, [_reply_segment(NOV10["reply"])])
    with caplog.at_level(logging.WARNING, logger="nous.api.runner"):
        shown = await _stream(runner, "s-broken")
        await asyncio.sleep(0)  # the error row is written in the background
    assert shown == NOV10["reply"] and cognitive.post_turn_texts == [NOV10["reply"]]
    assert caplog.text.count("promise gate failed") == 1  # review Minor 12: logged once
    assert "background work failed" not in caplog.text
    assert [log["outcome"] for log in store.logs] == ["error"]


async def test_a_gate_that_raises_leaves_the_run_turn_reply_unchanged(caplog):
    store = _BrokenStore()
    runner, _ = _runner("warn", store)
    runner._tool_loop = AsyncMock(return_value=(NOV10["reply"], [], {"input_tokens": 1, "output_tokens": 1}, []))
    with caplog.at_level(logging.WARNING, logger="nous.api.runner"):
        try:
            text, _ctx, _usage = await runner.run_turn("s-broken-rt", "go")
            await asyncio.sleep(0)  # the error row is written in the background
        finally:
            await runner.close()
    assert text == NOV10["reply"] and "promise gate failed" in caplog.text
    assert store.logs[0]["outcome"] == "error"


async def test_a_slow_gate_times_out_the_reply_goes_out_and_the_gate_is_stopped_at_its_bound(monkeypatch, caplog):
    """Review finding 1: a gate run past its timeout is cancelled (its transaction rolls back), not left running."""
    monkeypatch.setattr(runner_module, "PROMISE_GATE_TIMEOUT_SECONDS", 0.05)
    store = _SlowStore()
    runner, _ = _runner("warn", store, [_reply_segment(NOV10["reply"])])
    with caplog.at_level(logging.WARNING, logger="nous.api.runner"):
        shown = await asyncio.wait_for(_stream(runner, "s-slow"), timeout=3)
    assert shown == NOV10["reply"] and "took longer than" in caplog.text
    await asyncio.sleep(0.4)  # past the store's 0.3 s write
    assert not store.finished.is_set() and store.rows == {} and not runner._promise_gate_tasks
    assert [log["outcome"] for log in store.logs] == ["error"]  # the turn still counts in the gate's log


class _HungStore(FakeStore):
    """A gate write that never returns (a statement hung on the database), counting the writes running at once."""

    def __init__(self) -> None:
        super().__init__()
        self.running = 0
        self.peak = 0

    async def record_gate_turn(self, rows, log):
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.Event().wait()
        finally:
            self.running -= 1


class _GatedStore(FakeStore):
    """A gate write that waits until the test opens the gate."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def record_gate_turn(self, rows, log):
        self.started.set()
        await self.release.wait()
        return await super().record_gate_turn(rows, log)


async def test_shadow_returns_without_waiting_for_the_gate():
    store = _GatedStore()
    runner, _ = _runner("shadow", store)
    runner._tool_loop = AsyncMock(return_value=(NOV10["reply"], [], {"input_tokens": 1, "output_tokens": 1}, []))
    # Before the fix run_turn waited for the gate (up to its 2 s bound); the write here does not end on its own.
    text, _ctx, _usage = await asyncio.wait_for(runner.run_turn("s-shadow-fast", "go"), timeout=1.5)
    assert text == NOV10["reply"] and store.rows == {}  # returned while the write was still pending
    store.release.set()
    await runner.close()  # drains it
    assert len(store.rows) == 1


async def test_a_stream_turn_in_shadow_completes_while_the_gate_still_writes():
    """Review finding 1: the stream waited on the gate's write, so a consumer gone during it turned a delivered,
    stored reply into a cancelled turn (row error, F110 last reply). In shadow the stream no longer waits: it ends,
    recorded as a success, while the write is still in flight."""
    store, rows = _GatedStore(), _TurnRows()
    runner, cognitive = _runner("shadow", store, [_reply_segment(NOV10["reply"])])
    runner.set_tool_call_recorder(rows)
    remembered: list = []
    real_remember = runner._remember_reply

    def remember(ctx, session_id, reply, *, error):
        remembered.append(error)
        real_remember(ctx, session_id, reply, error=error)

    runner._remember_reply = remember
    out: list[str] = []

    async def consume() -> None:
        async for event in runner.stream_chat("s-gone-shadow", "go"):
            if event.type == "text_delta":
                out.append(event.text)

    await asyncio.wait_for(consume(), timeout=1.5)
    assert not store.release.is_set() and store.rows == {}  # the gate's write is still pending
    assert "".join(out) == NOV10["reply"]
    assert [t.error for t in rows.turns] == [None] and remembered == [None] and cognitive.post_turn_errors == [None]
    store.release.set()
    await runner.close()
    assert len(store.rows) == 1


async def test_a_hung_shadow_gate_write_does_not_outlive_its_bound(monkeypatch, caplog):
    monkeypatch.setattr(runner_module, "PROMISE_GATE_TIMEOUT_SECONDS", 0.05)
    store = _HungStore()
    runner, _ = _runner("shadow", store)
    runner._tool_loop = AsyncMock(return_value=(NOV10["reply"], [], {"input_tokens": 1, "output_tokens": 1}, []))
    with caplog.at_level(logging.WARNING, logger="nous.api.runner"):
        await runner.run_turn("s-hung", "go")
        await asyncio.sleep(0.3)
    assert store.running == 0 and not runner._promise_gate_tasks and "was stopped" in caplog.text
    assert [log["outcome"] for log in store.logs] == ["error"]


async def test_gate_writes_share_a_bounded_number_of_slots(monkeypatch):
    monkeypatch.setattr(runner_module, "PROMISE_GATE_TIMEOUT_SECONDS", 0.2)
    store = _HungStore()
    runner, _ = _runner("shadow", store)
    fork = runner.fork(MagicMock())
    runner._tool_loop = fork._tool_loop = AsyncMock(
        return_value=(NOV10["reply"], [], {"input_tokens": 1, "output_tokens": 1}, [])
    )
    for i in range(4):
        await runner.run_turn(f"s-slot-{i}", "go")
        await fork.run_turn(f"s-slot-fork-{i}", "go")
    await asyncio.sleep(0.05)
    assert store.peak == runner_module.PROMISE_GATE_MAX_CONCURRENT
    await runner.close()
    await fork.close()


async def test_close_drains_the_gate_work_in_flight(monkeypatch):
    monkeypatch.setattr(runner_module, "PROMISE_GATE_TIMEOUT_SECONDS", 0.2)
    store = _HungStore()
    runner, _ = _runner("shadow", store)
    runner._tool_loop = AsyncMock(return_value=(NOV10["reply"], [], {"input_tokens": 1, "output_tokens": 1}, []))
    await runner.run_turn("s-close-drain", "go")
    assert runner._promise_gate_tasks
    await runner.close()
    # The run was stopped at its bound and the error row it then started was waited for too.
    assert not runner._promise_gate_tasks and store.running == 0
    assert [log["outcome"] for log in store.logs] == ["error"]


async def test_close_drains_the_gate_work_of_the_forks_too(monkeypatch):
    """Re-review F: each fork kept its own task set, so the heartbeat's gate writes (they run on a fork) in flight at
    shutdown were not awaited by the main runner's close()."""
    monkeypatch.setattr(runner_module, "PROMISE_GATE_TIMEOUT_SECONDS", 0.2)
    store = _HungStore()
    runner, _ = _runner("shadow", store)
    fork = runner.fork(MagicMock())
    fork._tool_loop = AsyncMock(return_value=(NOV10["reply"], [], {"input_tokens": 1, "output_tokens": 1}, []))
    await fork.run_turn("s-fork-drain", "go")
    assert runner._promise_gate_tasks  # the fork's work is the runner's to drain
    await runner.close()
    assert not runner._promise_gate_tasks and store.running == 0
    assert [log["outcome"] for log in store.logs] == ["error"]
    await fork.close()


async def test_a_cancelled_turn_is_still_cancelled_while_the_gate_runs():
    store = _SlowStore()
    runner, _ = _runner("warn", store)
    runner._tool_loop = AsyncMock(return_value=(NOV10["reply"], [], {"input_tokens": 1, "output_tokens": 1}, []))
    task = asyncio.ensure_future(runner.run_turn("s-cancel", "go"))
    await asyncio.wait_for(store.started.wait(), timeout=3)  # the gate's 0.3 s write is under way
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(store.finished.wait(), timeout=3)  # the shielded write still completed
    await runner.close()


class _TurnRows:
    """The F108 recorder, keeping only what the gate's cancellation tests read."""

    def __init__(self) -> None:
        self.turns: list = []

    def record(self, rec) -> None:
        pass

    def record_turn(self, rec) -> None:
        self.turns.append(rec)


async def test_a_run_turn_cancelled_in_the_gate_still_writes_one_cancelled_turn_row():
    """Codex P2 on bdb41254: the gate's await sat between the cancelled-turn handler and the turn row."""
    store, rows = _SlowStore(), _TurnRows()
    runner, _ = _runner("warn", store)
    runner.set_tool_call_recorder(rows)
    runner._tool_loop = AsyncMock(return_value=(NOV10["reply"], [], {"input_tokens": 1, "output_tokens": 1}, []))
    task = asyncio.ensure_future(runner.run_turn("s-cancel-row", "go"))
    await asyncio.wait_for(store.started.wait(), timeout=3)  # the gate's 0.3 s write is under way
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(store.finished.wait(), timeout=3)
    await runner.close()
    assert [t.error for t in rows.turns] == ["cancelled"]


async def test_a_stream_cancelled_in_the_gate_writes_one_cancelled_turn_row():
    store, rows = _SlowStore(), _TurnRows()
    runner, cognitive = _runner("warn", store, [_reply_segment(NOV10["reply"])])
    runner.set_tool_call_recorder(rows)
    task = asyncio.ensure_future(_stream(runner, "s-cancel-stream"))
    await asyncio.wait_for(store.started.wait(), timeout=3)  # the gate's 0.3 s write is under way
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(store.finished.wait(), timeout=3)
    assert [t.error for t in rows.turns] == ["cancelled"]
    assert cognitive.post_turn_errors == [None]  # only the row: the reply was stored, post_turn sees it as before


async def test_commit_in_a_stream_turn_is_keyed_on_the_turn_id():
    """Codex P2 on bdb41254: commit's idempotency key is the runner's per-turn id, the one the turn row carries."""
    store, rows = FakeStore(), _TurnRows()
    commit = ("commit", {"what": "relaunch the chain", "due": "in 2 hours"})
    runner, _ = _runner("shadow", store, [_tool_segment(commit, commit), _reply_segment("Recorded.")])
    runner.set_tool_call_recorder(rows)
    await _stream(runner, "s-commit-key")
    [turn] = rows.turns
    assert len(store.rows) == 1 and {c["turn_id"] for c in store.calls} == {str(turn.id)}


async def test_a_consumer_that_closes_at_the_footer_loses_nothing():
    """The footer is the last text delta; a consumer that stops there (aclose) finds the reply stored and claimed."""
    store = FakeStore()
    runner, cognitive = _runner("warn", store, [_reply_segment(NOV10["reply"])])
    gen = runner.stream_chat("s-close", "go")
    deltas = []
    async for event in gen:
        if event.type == "text_delta":
            deltas.append(event.text)
            if len(deltas) == 2:  # the reply, then the footer
                break
    await gen.aclose()
    await runner.close()
    assert "C-0001" in deltas[1]
    assert _stored_reply(runner, "s-close") == NOV10["reply"] and cognitive.post_turn_texts == [NOV10["reply"]]


# ---- background turns: rows, never a footer ---------------------------------------------------------------------


async def test_a_background_run_turn_records_but_never_shows_a_footer():
    store = FakeStore()
    runner, _ = _runner("warn", store)
    runner._tool_loop = AsyncMock(return_value=(NOV10["reply"], [], {"input_tokens": 1, "output_tokens": 1}, []))
    try:
        text, _ctx, _usage = await runner.run_turn(
            "subtask-abc", "check the hero", context=ExecutionContext(kind="subtask", session_id="subtask-abc")
        )
    finally:
        await runner.close()
    [row] = store.rows.values()
    assert text == NOV10["reply"] and row.source_kind == "subtask"
    assert store.logs[0]["context_kind"] == "subtask"


@pytest.mark.parametrize("kind", ["interactive", "continuation", "dag_summary"])
async def test_a_turns_gate_rows_carry_its_kind(kind):
    """F111 wake-ups: only a row of an interactive turn may be woken, so the runner passes the turn's kind
    (dag_summary is a chat_turn row by source_kind, and must still not wake)."""
    store = FakeStore()
    runner, _ = _runner("shadow", store)
    runner._tool_loop = AsyncMock(return_value=(NOV10["reply"], [], {"input_tokens": 1, "output_tokens": 1}, []))
    lineage = {"authority": "internal_only", "intention_id": uuid.uuid4(), "root_intention_id": uuid.uuid4()}
    ctx = ExecutionContext(kind=kind, session_id="s-kind", **(lineage if kind == "continuation" else {}))
    try:
        await runner.run_turn("s-kind", "check the hero", context=ctx)
    finally:
        await runner.close()
    assert store.calls and all(c["evidence"]["turn_kind"] == kind for c in store.calls)


async def test_a_subtask_ended_by_its_report_tool_is_gated_on_the_report():
    """Codex P2 on b946f69f: the loop returns "Report submitted." for such a turn; the gate reads the report."""
    store = FakeStore()
    runner, _ = _runner("shadow", store)
    report = ToolResult(
        tool_name="submit_final_report",
        arguments={"summary": "The hero copy is fixed. I'll redeploy the site tomorrow."},
        result="Report accepted.",
    )
    runner._tool_loop = AsyncMock(
        return_value=("Report submitted.", [report], {"input_tokens": 1, "output_tokens": 1}, [])
    )
    try:
        text, _ctx, _usage = await runner.run_turn(
            "subtask-rep", "fix the hero", context=ExecutionContext(kind="subtask", session_id="subtask-rep")
        )
    finally:
        await runner.close()
    [row] = store.rows.values()
    assert (
        text == "Report submitted." and row.what == "I'll redeploy the site tomorrow." and row.source_kind == "subtask"
    )


# ---- 11. commit in every context --------------------------------------------------------------------------------


def _offered(runner: AgentRunner, ctx: ExecutionContext, *, is_subtask: bool) -> set[str]:
    tools = runner._offered_tools(ctx, "conversation", is_subtask=is_subtask, tool_filter=None, refuse_active=False)
    return {t["name"] for t in tools}


def test_a_subtask_turn_is_offered_commit_but_not_schedule_task():
    runner, _ = _runner("shadow", FakeStore())
    names = _offered(runner, ExecutionContext(kind="subtask", session_id="subtask-1"), is_subtask=True)
    assert "commit" in names and "schedule_task" not in names


@pytest.mark.parametrize("kind", ["heartbeat_triage", "dag_node", "scheduled", "background"])
def test_background_kinds_are_offered_commit(kind):
    runner, _ = _runner("shadow", FakeStore())
    names = _offered(runner, ExecutionContext(kind=kind, session_id="bg-1"), is_subtask=False)
    assert "commit" in names
    if kind == "heartbeat_triage":
        assert "dag_create" not in names  # triage stays local-only: commit is a write, not a spawn


def test_commit_is_not_excluded_from_subtasks():
    assert "commit" not in runner_module._SUBTASK_EXCLUDED_TOOLS


async def test_commit_dispatched_from_a_subtask_turn_is_authorized_and_stamped_subtask():
    store = FakeStore()
    runner, _ = _runner("shadow", store)
    ctx = ExecutionContext(kind="subtask", session_id="subtask-9")
    assert runner._authorize_tool_call(ctx, "commit", frozenset({"commit"}), "subtask-9", {}) is None
    text, is_error = await runner._dispatcher.dispatch(
        "commit",
        {"what": "propose the Nov 13 review", "due": "in 1 day", "_context_kind": "interactive"},
        session_id="subtask-9",
        turn_number=2,
        context=ctx,
    )
    assert not is_error and text.startswith("Commitment C-0001 recorded")
    assert store.calls[0]["source_kind"] == "subtask"  # the model's own _context_kind was dropped


# ---- 15. /drop --------------------------------------------------------------------------------------------------


async def test_drop_from_the_owner_chat_posts_and_answers_in_fixed_words():
    bot = _bot({"/commitments/42/drop": (200, {"short_id": "C-0042", "status": "cancelled", "changed": True})})
    await bot._handle_update(_message("/drop C-0042"))
    assert bot._http.calls == [("/commitments/42/drop", {"actor": "telegram:42"})]
    assert _sent(bot) == ["Dropped C-0042; it will not be followed up."]
    bot._chat_streaming.assert_not_called()


async def test_done_and_a_repeat_drop_answer_in_fixed_words():
    bot = _bot(
        {
            "/commitments/7/done": (200, {"short_id": "C-0007", "status": "done", "changed": True}),
            "/commitments/8/drop": (200, {"short_id": "C-0008", "status": "cancelled", "changed": False}),
        }
    )
    await bot._handle_update(_message("/done C-7"))
    await bot._handle_update(_message("/drop c-0008"))
    assert _sent(bot) == ["Marked C-0007 as done.", "C-0008 was already closed; nothing changed."]


@pytest.mark.parametrize("text", ["/drop", "/drop C-1 C-2", "/drop everything", "/drop ../x"])
async def test_drop_without_one_id_is_not_ours(text):
    bot = _bot()
    await bot._handle_update(_message(text))
    assert _sent(bot) == []
    bot._chat_streaming.assert_called_once()


async def test_drop_from_another_chat_goes_on_to_chat():
    bot = _bot()
    await bot._handle_update(_message("/drop C-0042", chat=99, user=42))
    assert _sent(bot) == [] and bot._chat_streaming.call_count == 1


async def test_drop_of_an_unknown_id_is_answered_not_passed_to_chat():
    bot = _bot()
    await bot._handle_update(_message("/drop C-0042"))  # 404: no such commitment
    assert _sent(bot) == ["No commitment C-0042."]
    bot._chat_streaming.assert_not_called()


async def test_the_route_answers_400_404_and_500_without_a_database(monkeypatch):
    from nous.api import commitment_routes

    async def boom(self, short_id, status, *, close_reason=None, evidence=None):
        raise RuntimeError("database is down")

    monkeypatch.setattr(commitment_routes.CommitmentStore, "mark", boom)
    app = Starlette(routes=build_commitment_routes(database=None, settings=_route_settings("a")))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t", headers=OWNER_HEADERS
    ) as client:
        bad = await client.post("/commitments/nope/drop")
        verb = await client.post("/commitments/C-1/explode")
        down = await client.post("/commitments/C-1/done")
    assert (bad.status_code, verb.status_code, down.status_code) == (400, 404, 500)


async def _ledger_tables_exist(db) -> bool:
    from sqlalchemy import text

    async with db.session() as s:
        return bool((await s.execute(text("SELECT to_regclass('brain.commitments') IS NOT NULL"))).scalar())


@pytest.mark.postgres_only
async def test_the_drop_route_cancels_the_row_and_the_watcher_never_sees_it(db):
    assert await _ledger_tables_exist(db)
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import text

    from nous.brain.commitments import CommitmentStore

    agent = f"pg-drop-{uuid.uuid4().hex[:8]}"
    store = CommitmentStore(db, agent)
    app = Starlette(routes=build_commitment_routes(database=db, settings=_route_settings(agent)))
    try:
        row = await store.create_idempotent(
            source_kind="chat_stream",
            detected_by="gate",
            promise_text=NOV10["reply"][-46:],
            what="I'll remove it (option A) unless you object.",
            due_at=datetime.now(UTC) + timedelta(minutes=1),
            turn_id="t1",
            consent="silence",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t", headers=OWNER_HEADERS
        ) as client:
            first = await client.post(f"/commitments/{row.label}/drop", json={"actor": "telegram:42"})
            again = await client.post(f"/commitments/{row.short_id}/drop", json={})
            missing = await client.post("/commitments/C-999999999/drop", json={})
            bad = await client.post("/commitments/nope/drop", json={})
            verb = await client.post(f"/commitments/{row.short_id}/explode", json={})
        assert first.status_code == 200 and first.json() == {
            "short_id": row.label,
            "status": "cancelled",
            "changed": True,
        }
        assert again.status_code == 200 and again.json()["changed"] is False
        assert (missing.status_code, bad.status_code, verb.status_code) == (404, 400, 404)
        later = datetime.now(UTC) + timedelta(hours=2)
        assert await store.list_watchable(now=later) == []  # a dropped row is never pinged
        async with db.session() as s:
            evidence = (
                await s.execute(text("SELECT evidence->>'actor' FROM brain.commitments WHERE id = :id"), {"id": row.id})
            ).scalar()
        assert evidence == "telegram:42"  # review finding 5: who closed it is recorded
    finally:
        async with db.session() as s:
            await s.execute(text("DELETE FROM brain.commitments WHERE agent_id = :a"), {"a": agent})
            await s.commit()


# ---- review finding 5: the owner routes need the owner's secret; the agent's shell never sees it -------------------


async def _close(settings, headers=None):
    """POST /commitments/C-7/done with a store whose mark records its arguments."""
    from nous.api import commitment_routes

    seen: list = []

    class Store(commitment_routes.CommitmentStore):
        async def mark(self, short_id, status, *, close_reason=None, evidence=None):
            seen.append((short_id, status, close_reason, evidence))
            return SimpleNamespace(label="C-0007", status=status), True

    original = commitment_routes.CommitmentStore
    commitment_routes.CommitmentStore = Store
    try:
        app = Starlette(routes=build_commitment_routes(database=None, settings=settings))
    finally:
        commitment_routes.CommitmentStore = original
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post("/commitments/C-7/done", json={"actor": "telegram:42"}, headers=headers or {})
    return response, seen


@pytest.mark.parametrize(
    "headers", [None, {"X-Nous-Owner-Secret": "wrong"}, {"X-Nous-Owner-Secret": ""}], ids=["none", "wrong", "empty"]
)
async def test_the_owner_route_refuses_a_call_without_the_secret(headers, caplog):
    with caplog.at_level(logging.WARNING, logger="nous.api.commitment_routes"):
        response, seen = await _close(_route_settings("a"), headers)
    assert response.status_code == 403 and seen == [] and "refused a commitment close" in caplog.text


async def test_the_owner_route_with_the_secret_closes_and_records_the_actor():
    response, seen = await _close(_route_settings("a"), OWNER_HEADERS)
    assert response.status_code == 200 and response.json()["status"] == "done"
    assert seen == [(7, "done", "owner_done", {"actor": "telegram:42"})]


async def test_the_owner_route_refuses_everything_when_no_secret_is_set(caplog):
    with caplog.at_level(logging.WARNING, logger="nous.api.commitment_routes"):
        response, seen = await _close(_route_settings("a", secret=None), OWNER_HEADERS)
    assert response.status_code == 403 and seen == []
    assert "NOUS_OWNER_ROUTE_SECRET_SHA256 is not set" in caplog.text


async def test_the_owner_route_takes_the_digest_sha256sum_prints():
    """Re-review D: ``printf %s "$SECRET" | sha256sum`` prints the digest and "  -"; the first field is the digest."""
    digest = hashlib.sha256(OWNER_SECRET.encode()).hexdigest()
    settings = SimpleNamespace(agent_id="a", owner_route_secret_sha256=f"{digest.upper()}  -\n")
    response, seen = await _close(settings, OWNER_HEADERS)
    assert response.status_code == 200 and len(seen) == 1


@pytest.mark.parametrize("digest", ["not-a-digest", "é" * 64, "ab" * 31], ids=["words", "non-ascii", "short"])
async def test_an_owner_route_digest_that_is_no_sha256_refuses_and_says_so(digest, caplog):
    with caplog.at_level(logging.WARNING, logger="nous.api.commitment_routes"):
        response, seen = await _close(SimpleNamespace(agent_id="a", owner_route_secret_sha256=digest), OWNER_HEADERS)
    assert response.status_code == 403 and seen == []
    assert caplog.text.count("is not a SHA-256 digest (64 hex characters)") == 2  # once at start, once per call
    assert "no valid X-Nous-Owner-Secret" not in caplog.text


async def test_create_app_with_a_digest_that_is_no_str_builds_and_refuses_every_close(caplog):
    """A settings object whose digest is not a str (a ``MagicMock`` in older tests) builds the app; the routes fail
    closed."""
    from nous.api.rest import create_app

    with caplog.at_level(logging.WARNING, logger="nous.api.commitment_routes"):
        app = create_app(
            runner=MagicMock(),
            brain=MagicMock(),
            heart=MagicMock(),
            cognitive=MagicMock(),
            database=MagicMock(),
            settings=MagicMock(agent_id="a"),
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            response = await client.post("/commitments/C-7/done", json={"actor": "telegram:42"}, headers=OWNER_HEADERS)
    assert response.status_code == 403
    assert "NOUS_OWNER_ROUTE_SECRET_SHA256 is not set" in caplog.text


def test_the_api_settings_hold_only_the_digest():
    assert "owner_route_secret" not in Settings.model_fields
    assert Settings.model_fields["owner_route_secret_sha256"].default == ""


async def test_the_bot_sends_the_secret_to_the_commitment_route_only():
    bot = _bot({"/commitments/42/drop": (200, {"short_id": "C-0042", "status": "cancelled", "changed": True})})
    bot.owner_route_secret = OWNER_SECRET
    sent_headers: list = []
    post = bot._http.post

    async def recording_post(url, json=None, timeout=None, headers=None):  # noqa: A002 - httpx's keyword
        sent_headers.append(headers)
        return await post(url, json=json, timeout=timeout)

    bot._http.post = recording_post
    await bot._handle_update(_message("/drop C-0042"))
    assert sent_headers == [OWNER_HEADERS] and _sent(bot) == ["Dropped C-0042; it will not be followed up."]


async def test_a_refused_bot_is_told_closing_is_not_set_up():
    bot = _bot({"/commitments/42/drop": (403, {"error": "forbidden"})})
    await bot._handle_update(_message("/drop C-0042"))
    assert _sent(bot) == ["Could not close C-0042: closing commitments is not set up."]


@pytest.mark.skipif(sys.platform == "win32", reason="bash tool runs cmd.exe on Windows; ${VAR:-absent} is not expanded")
async def test_the_agents_bash_never_inherits_the_owner_secret(monkeypatch, tmp_path):
    """The secret belongs to the bot's process; should it be set in the API's by mistake, bash still does not see
    it (run_python runs in this process, which is why the API holds only the digest)."""
    from nous.api.builtin_tools import bash_tool

    monkeypatch.setenv("NOUS_OWNER_ROUTE_SECRET", OWNER_SECRET)
    monkeypatch.setenv("NOUS_OTHER_VALUE_FOR_TEST", "kept")
    out = await bash_tool(
        'echo "[${NOUS_OWNER_ROUTE_SECRET:-absent}] [$NOUS_OTHER_VALUE_FOR_TEST]"', _workspace_dir=str(tmp_path)
    )
    text = out["content"][0]["text"]
    assert "[absent] [kept]" in text and OWNER_SECRET not in text


@pytest.mark.skipif(sys.platform == "win32", reason="bash tool runs cmd.exe on Windows; ${VAR:-absent} is not expanded")
async def test_the_agents_bash_never_inherits_the_outside_judges_key(monkeypatch, tmp_path):
    """F118: a key only the outside judge uses is not passed to the commands the agent runs."""
    from nous.api.builtin_tools import bash_tool

    judge_key = "judge-key-value-for-test"
    monkeypatch.setenv("TYPESAFE_API_KEY", judge_key)
    monkeypatch.setenv("NOUS_OTHER_VALUE_FOR_TEST", "kept")
    out = await bash_tool(
        'echo "[${TYPESAFE_API_KEY:-absent}] [$NOUS_OTHER_VALUE_FOR_TEST]"', _workspace_dir=str(tmp_path)
    )
    text = out["content"][0]["text"]
    assert "[absent] [kept]" in text and judge_key not in text


# ---- F111 PR B1: Minor 11, the stage-2 scheduler and the dead-man line --------------------------------------------


async def test_commit_in_a_stream_turn_is_stamped_chat_stream():
    store = FakeStore()
    commit = ("commit", {"what": "relaunch the chain", "due": "in 2 hours"})
    runner, _ = _runner("shadow", store, [_tool_segment(commit), _reply_segment("Recorded.")])
    await _stream(runner, "s-commit-stream")
    assert [c["source_kind"] for c in store.calls] == ["chat_stream"]


async def test_commit_in_a_run_turn_is_stamped_chat_turn():
    store = FakeStore()
    runner, _ = _runner("shadow", store)
    try:
        await runner._dispatch_with_ledger(
            ExecutionContext(kind="interactive"),
            "commit",
            {"what": "relaunch the chain", "due": "in 2 hours"},
            session_id="s-commit-rt",
            ledger=None,
            keys_this_turn=set(),
            dag_node_id=None,
            turn_number=1,
            is_background=False,
            turn_id=uuid.uuid4(),
        )
    finally:
        await runner.close()
    assert [c["source_kind"] for c in store.calls] == ["chat_turn"]


class _Scheduler:
    """A ClassifierScheduler stand-in: records submits and the drain."""

    def __init__(self) -> None:
        self.submitted: list = []
        self.closed = 0

    def submit(self, row):
        self.submitted.append(row)
        return None

    async def close(self, timeout: float = 5.0) -> None:
        self.closed += 1


async def test_the_gate_hands_its_written_rows_to_the_scheduler_and_close_drains_it():
    store, sched = FakeStore(), _Scheduler()
    runner, _ = _runner("shadow", store, [NOV10_READS, _reply_segment(NOV10["reply"])], gate=False)
    runner.set_promise_gate(PromiseGate(store, runner._settings, classifier=sched))
    runner.set_promise_classifier(sched)
    await _stream(runner, "s-sched")  # closes the runner
    [row] = store.rows.values()
    assert [r.id for r in sched.submitted] == [row.id] and sched.closed == 1


async def test_an_awaiting_user_row_is_not_sent_to_stage_2():
    """Review M6: the watcher never reads awaiting_user rows, so stage 2 has nothing to decide for them."""
    store, sched = FakeStore(), _Scheduler()
    reply = "Done with the review. I'll merge it once you confirm. I'll relaunch the chain at 18:15 UTC."
    runner, _ = _runner("shadow", store, [_reply_segment(reply)], gate=False)
    runner.set_promise_gate(PromiseGate(store, runner._settings, classifier=sched))
    await _stream(runner, "s-await-stage2")
    kinds = sorted(r.kind for r in store.rows.values())
    assert kinds == ["action", "awaiting_user"]
    assert [r.kind for r in sched.submitted] == ["action"]


async def test_a_forks_close_does_not_drain_the_scheduler():
    store, sched = FakeStore(), _Scheduler()
    runner, _ = _runner("shadow", store)
    runner.set_promise_classifier(sched)
    fork = runner.fork(MagicMock())
    await fork.close()
    assert sched.closed == 0
    await runner.close()
    assert sched.closed == 1


class _Watcher:
    """A stalled watcher: a line once per stall, like CommitmentWatcher.dead_man_line."""

    LINE = "⚠ Commitment watcher has not run since 09:00 UTC; overdue promises are not being checked."

    def __init__(self, stalled: bool = True) -> None:
        self.stalled, self.calls = stalled, 0

    def dead_man_line(self, now=None):
        self.calls += 1
        if not self.stalled or self.calls > 1:
            return None
        return self.LINE


@pytest.mark.parametrize("mode", ["shadow", "warn"])
async def test_the_dead_man_line_follows_a_stream_chat_reply_once_and_is_never_stored(mode):
    store, watcher = FakeStore(), _Watcher()
    reply = "All good, nothing pending."
    runner, cognitive = _runner(mode, store, [_reply_segment(reply), _reply_segment(reply)])
    runner.set_commitment_watcher(watcher)
    shown = await _stream(runner, "s-deadman")
    assert shown == f"{reply}\n\n{_Watcher.LINE}"
    assert _stored_reply(runner, "s-deadman") == reply and cognitive.post_turn_texts == [reply]
    again = await _stream(runner, "s-deadman")
    assert again == reply  # once per stall


async def test_the_dead_man_line_follows_a_run_turn_reply_and_is_never_stored():
    store, watcher = FakeStore(), _Watcher()
    runner, cognitive = _runner("shadow", store)
    runner.set_commitment_watcher(watcher)
    runner._tool_loop = AsyncMock(return_value=("Done.", [], {"input_tokens": 1, "output_tokens": 1}, []))
    try:
        text, _ctx, _usage = await runner.run_turn("s-deadman-rt", "go")
    finally:
        await runner.close()
    assert text == f"Done.\n\n{_Watcher.LINE}"
    assert _stored_reply(runner, "s-deadman-rt") == "Done." and cognitive.post_turn_texts == ["Done."]


async def test_no_dead_man_line_on_an_errored_run_turn():
    """Review M10: an errored turn carries no dead-man line and does not use up the stall. In run_turn every path that
    sets ``error`` also re-raises before the line is built, so this pins the order (the line after the re-raise), not
    the ``not error`` guard beside it, which no input reaches."""
    store, watcher = FakeStore(), _Watcher()
    runner, _ = _runner("shadow", store)
    runner.set_commitment_watcher(watcher)
    runner._tool_loop = AsyncMock(side_effect=RuntimeError("model down"))
    try:
        with pytest.raises(RuntimeError, match="model down"):
            await runner.run_turn("s-deadman-err", "go")
    finally:
        await runner.close()
    assert watcher.calls == 0


async def test_no_dead_man_line_on_an_errored_stream_turn():
    """Review M10, the stream path: an error mid-reply re-raises before the line, and the stall is kept."""
    store, watcher = FakeStore(), _Watcher()
    runner, _ = _runner("shadow", store)
    runner.set_commitment_watcher(watcher)

    async def broken_stream(*args, **kwargs):
        yield StreamEvent(type="text_delta", text="Half a repl")
        raise RuntimeError("stream dropped")

    runner._call_api_stream = MagicMock(side_effect=broken_stream)
    with pytest.raises(RuntimeError, match="stream dropped"):
        await _stream(runner, "s-deadman-stream-err")
    assert watcher.calls == 0


async def test_no_dead_man_line_without_a_stall_or_a_watcher():
    for watcher in (_Watcher(stalled=False), None):
        store = FakeStore()
        runner, _ = _runner("shadow", store, [_reply_segment("Fine.")])
        runner.set_commitment_watcher(watcher)
        assert await _stream(runner, "s-nostall") == "Fine."


@pytest.mark.parametrize(
    ("kind", "session"),
    [("subtask", "s-bg"), ("dag_node", "s-bg"), ("dag_summary", "s-bg"), ("heartbeat_triage", "s-bg"),
     ("mcp", "s-mcp"), ("interactive", "claude-job-1234")],
)  # fmt: skip
async def test_no_dead_man_line_outside_a_live_chat_turn(kind, session):
    store, watcher = FakeStore(), _Watcher()
    runner, _ = _runner("shadow", store)
    runner.set_commitment_watcher(watcher)
    assert runner._dead_man_line(ExecutionContext(kind=kind), session) is None
    assert watcher.calls == 0  # the stall is not used up on a reply nobody reads
    await runner.close()


async def test_the_forks_share_the_watcher():
    runner, _ = _runner("shadow", FakeStore())
    fork = runner.fork(MagicMock())
    watcher = _Watcher()
    runner.set_commitment_watcher(watcher)
    assert fork._commitment_watcher is watcher
    await fork.close()
    await runner.close()
