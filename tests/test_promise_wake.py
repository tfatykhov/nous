"""F111 precision fix and wake-ups: owner-gated offers, C-id backing, heartbeat rows, the 24 h default, the watcher's
one internal_only DAG per overdue real promise, its daily cap and its one ping when the work ended unclosed, the
``commitment_close`` tool and migration 145. The store and DAG tests run on Postgres."""

from __future__ import annotations

import functools
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text

from nous.brain import intentions
from nous.brain.commitments import CommitmentStore
from nous.cognitive.promise_gate import PromiseDetector, PromiseGate
from nous.config import Settings
from nous.heartbeat.commitment_watcher import CommitmentWatcher
from nous.heartbeat.send_result import SendResult
from nous.storage.models import Intention

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
GRACE = 900
MIGRATION_145 = Path(__file__).resolve().parents[1] / "sql" / "migrations" / "145_commitments_close_before_fix.sql"


# ---- 1a. owner-gated offers are awaiting_user ------------------------------------------------------------------


@pytest.mark.parametrize(
    "sentence",
    [
        "Say yes and I'll send the three drafts to the printer today.",
        "Send them over and I'll merge them into the deck later.",
        "Approve it and I'll deploy the change after lunch.",
        "After you merge PR 12 I'll deploy it to the box.",
        "When you're next in a live session I'll walk the migration with you and apply it.",
        "Once you're back I'll restart the importer.",
        "I'll apply the schema change in our next live session.",
        "When the tickets are booked, send them over and I'll file them in the travel folder.",
        "Once CI is green and you merge, I'll deploy it to the box.",
    ],
)
def test_an_owner_gated_offer_is_awaiting_user(sentence):
    [promise] = PromiseDetector().scan(sentence, now=NOW)
    assert promise.kind == "awaiting_user"


@pytest.mark.parametrize(
    "sentence",
    [
        "I'll send the summary later and merge it after.",
        "I'll deploy it tomorrow.",
        "I'll restart the importer when the backup finishes.",
        "Merge conflicts are fixed and I'll push the branch tonight.",
        "Review is done and I'll send the summary tomorrow.",
        "I'll write up the live session notes tonight.",
        "I'll finish the report tomorrow when you're in Paris.",
        "I'll restart the importer once you're asleep.",
        "After lunch, give or take an hour, and I'll have the report done tomorrow.",
    ],
)
def test_a_promise_of_the_agent_alone_stays_an_action(sentence):
    [promise] = PromiseDetector().scan(sentence, now=NOW)
    assert promise.kind == "action"


# ---- 1e. the default deadline ----------------------------------------------------------------------------------


def test_a_promise_with_no_time_is_due_in_a_day():
    [promise] = PromiseDetector().scan("I'll fix the flaky importer later.", now=NOW)
    assert promise.due_at == NOW + timedelta(days=1) and not promise.due_parsed
    assert Settings.model_fields["promise_gate_default_due_minutes"].default == 1440


# ---- 1b, 1c. the gate on Postgres ------------------------------------------------------------------------------


@pytest.fixture
async def store(db):
    agent = f"pg-wake-{uuid.uuid4().hex[:8]}"
    yield CommitmentStore(db, agent)
    async with db.session() as s:
        for table in ("brain.commitments", "nous_system.promise_gate_log", "brain.intentions"):
            await s.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": agent})
        await s.execute(
            text(
                "DELETE FROM nous_system.dag_nodes WHERE dag_id IN "
                "(SELECT id FROM nous_system.execution_dags WHERE agent_id = :a)"
            ),
            {"a": agent},
        )
        await s.execute(text("DELETE FROM nous_system.execution_dags WHERE agent_id = :a"), {"a": agent})
        await s.commit()


def _gate(store) -> PromiseGate:
    settings = SimpleNamespace(
        promise_gate_enabled=True,
        promise_gate_mode="shadow",
        promise_gate_default_due_minutes=1440,
        promise_gate_grace_seconds=GRACE,
    )
    return PromiseGate(store, settings)


async def _commit_row(store, name: str, *, due: datetime, now: datetime, **over: Any):
    spec = dict(
        source_kind="chat_stream",
        detected_by="tool",
        promise_text=f"Rebuild the {name} index and post the counts",
        what=f"Rebuild the {name} index and post the counts",
        due_at=due,
        session_id="s1",
        turn_id=f"turn-{name}",
        grace_seconds=GRACE,
        evidence={"due_parsed": True, "turn_kind": "interactive"},
        now=now,
    )
    spec.update(over)
    return await store.create_idempotent(**spec)


@pytest.mark.postgres_only
@pytest.mark.parametrize("named", ["{label}", "`{label}`"])
async def test_a_sentence_naming_a_live_commitment_is_backed(store, named):
    live = await _commit_row(store, "orders", due=datetime.now(UTC) + timedelta(hours=2), now=datetime.now(UTC))
    reply = f"When the indexer finishes I'll close {named.format(label=live.label)} and merge the counts later."
    outcome = await _gate(store).run(
        reply, [], path="stream", session_id="s9", turn_id="t9", context_kind="continuation"
    )
    assert (outcome.detected, outcome.backed, outcome.unbacked) == (1, 1, 0) and outcome.labels == []


@pytest.mark.postgres_only
async def test_a_sentence_naming_a_closed_commitment_is_not_backed(store):
    closed = await _commit_row(store, "users", due=datetime.now(UTC) + timedelta(hours=2), now=datetime.now(UTC))
    await store.mark(closed.short_id, "done", close_reason="owner_done")
    reply = f"When the indexer finishes I'll close {closed.label} and merge the counts later."
    outcome = await _gate(store).run(reply, [], path="stream", session_id="s9", turn_id="t9", context_kind=None)
    assert (outcome.backed, outcome.unbacked) == (0, 1)


@pytest.mark.postgres_only
async def test_a_heartbeat_promise_waits_for_the_owner_and_silence_is_no_consent(store):
    reply = "I'll restart the worker in 2 hours unless you object."
    outcome = await _gate(store).run(
        reply, [], path="run_turn", session_id="hb", turn_id="t1", context_kind="heartbeat_triage"
    )
    [label] = outcome.labels
    row = await store.get(int(label.split("-")[1]))
    assert (row.kind, row.consent, row.source_kind) == ("awaiting_user", "none", "heartbeat")


@pytest.mark.postgres_only
async def test_the_gate_stores_the_turns_kind(store):
    outcome = await _gate(store).run(
        "I'll rerun the import tomorrow.", [], path="run_turn", session_id="s", turn_id="t", context_kind="dag_summary"
    )
    row = await store.get(int(outcome.labels[0].split("-")[1]))
    assert (row.evidence["turn_kind"], row.source_kind) == ("dag_summary", "chat_turn")


# ---- 2. the watcher's wake-ups ---------------------------------------------------------------------------------


class Send:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def __call__(self, message: str) -> SendResult:
        self.messages.append(message)
        return SendResult.SENT


def _settings(agent: str, **over: Any) -> Settings:
    base = dict(
        agent_id=agent,
        intentions_enabled=True,
        continuation_enabled=True,
        result_inbox_enabled=True,
        telegram_bot_token="1:a",
        telegram_chat_id="42",
        heartbeat_quiet_start=0,
        heartbeat_quiet_end=0,
        promise_wake_max_per_day=5,
    )
    settings = Settings(_env_file=None, **{**base, **over})
    settings._promise_wake_mode = "on"
    return settings


def _watcher(store, settings, t0, send=None, classifier=None):
    from nous.dag.store import DAGStore

    settings.promise_watcher_since = (t0 - timedelta(minutes=5)).isoformat()
    w = CommitmentWatcher(store, settings, send or Send(), classifier=classifier, started_at=t0)
    assert w.start_checks()
    orchestrator = AsyncMock()
    w.set_dag(DAGStore(store._db, store._agent_id, settings), orchestrator)
    return w, orchestrator


async def _due_row(store, name: str, t0: datetime, **over: Any):
    return await _commit_row(store, name, due=t0 + timedelta(seconds=60), now=t0, **over)


def _past(t0: datetime) -> datetime:
    return t0 + timedelta(seconds=60 + GRACE + 1)


async def _dag_intentions(store) -> list[Intention]:
    async with store._db.session() as s:
        return list((await s.execute(select(Intention).where(Intention.agent_id == store._agent_id))).scalars().all())


@pytest.mark.postgres_only
async def test_an_overdue_promise_gets_one_internal_only_wake_up_and_no_ping(store):
    t0 = datetime.now(UTC)
    row = await _due_row(store, "orders", t0)
    send = Send()
    w, orchestrator = _watcher(store, _settings(store._agent_id), t0, send)
    await w.run_once(_past(t0))
    assert send.messages == []
    [intention] = await _dag_intentions(store)
    assert (intention.authority, intention.origin_kind, intention.wake_policy, intention.source_kind) == (
        "internal_only",
        "promise_wake",
        "continue",
        "dag",
    )
    linked = await store.get(row.short_id)
    assert (linked.status, linked.artifact_kind, linked.artifact_id) == ("backed", "dag", intention.source_id)
    assert linked.evidence["wake"]["state"] == "started"
    orchestrator.start_dag.assert_awaited_once()
    async with store._db.session() as s:
        instructions = (
            await s.execute(
                text("SELECT instructions FROM nous_system.dag_nodes WHERE dag_id = CAST(:d AS UUID)"),
                {"d": intention.source_id},
            )
        ).scalar_one()
    assert f"Commitment {row.label} is overdue" in instructions and "commitment_close" in instructions
    assert f"<promise>{row.promise_text}</promise>" in instructions
    # The next run: the row is backed and its work still runs, so no second DAG and no ping.
    await w.run_once(_past(t0) + timedelta(minutes=5))
    assert len(await _dag_intentions(store)) == 1 and send.messages == []


@pytest.mark.postgres_only
async def test_when_the_wake_ups_work_ends_unclosed_the_owner_is_pinged_once(store):
    t0 = datetime.now(UTC)
    row = await _due_row(store, "orders", t0)
    closed = await _due_row(store, "users", t0)
    send = Send()
    w, _ = _watcher(store, _settings(store._agent_id), t0, send)
    await w.run_once(_past(t0))
    await store.mark(closed.short_id, "done", close_reason="agent_done")  # the wake-up closed this one
    async with store._db.session() as s:
        await s.execute(
            text("UPDATE brain.intentions SET state = 'closed' WHERE agent_id = :a"), {"a": store._agent_id}
        )
        await s.commit()
    await w.run_once(_past(t0) + timedelta(minutes=5))
    [message] = send.messages
    assert f"{row.label} " in message and "(worked on, not closed)" in message and closed.label not in message
    await w.run_once(_past(t0) + timedelta(minutes=10))
    assert len(send.messages) == 1


@pytest.mark.postgres_only
async def test_a_wake_up_still_waiting_on_the_owner_is_not_pinged(store):
    t0 = datetime.now(UTC)
    await _due_row(store, "orders", t0)
    send = Send()
    w, _ = _watcher(store, _settings(store._agent_id), t0, send)
    await w.run_once(_past(t0))
    async with store._db.session() as s:
        await s.execute(
            text("UPDATE brain.intentions SET state = 'awaiting_owner' WHERE agent_id = :a"), {"a": store._agent_id}
        )
        await s.commit()
    await w.run_once(_past(t0) + timedelta(minutes=5))
    assert send.messages == []


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    "case",
    ["switch_off", "cap_zero", "intentions_off", "continuation_off", "not_promise_kind"],
)
async def test_without_a_wake_up_the_row_gets_the_ping(store, case, caplog):
    t0 = datetime.now(UTC)
    over: dict[str, Any] = {}
    row_over: dict[str, Any] = {}
    if case == "cap_zero":
        over["promise_wake_max_per_day"] = 0
    elif case == "intentions_off":
        over["intentions_enabled"] = False
    elif case == "continuation_off":
        over["continuation_enabled"] = False
    elif case == "not_promise_kind":
        row_over["kind"] = "follow_up"
    settings = _settings(store._agent_id, **over)
    if case == "switch_off":
        settings._promise_wake_mode = "off"
    row = await _due_row(store, "orders", t0, **row_over)
    send = Send()
    w, orchestrator = _watcher(store, settings, t0, send)
    await w.run_once(_past(t0))
    assert await _dag_intentions(store) == [] and orchestrator.start_dag.await_count == 0
    [message] = send.messages
    assert row.label in message
    blocked = "wake-ups are on but cannot run" in caplog.text
    assert blocked == (case in ("cap_zero", "intentions_off", "continuation_off"))


@pytest.mark.postgres_only
@pytest.mark.parametrize("verdict", [None, "promise", "error"])
async def test_a_gate_row_of_a_chat_turn_is_woken_only_when_stage_2_called_it_a_promise(store, verdict):
    """A said promise wakes only with stage 2's promise verdict; without one it gets the ping."""
    t0 = datetime.now(UTC)
    evidence: dict[str, Any] = {"due_parsed": False, "turn_kind": "interactive"}
    if verdict:
        evidence["stage2"] = {"verdict": verdict, "attempts": 2}
    row = await _due_row(store, "orders", t0, detected_by="gate", evidence=evidence)
    send = Send()
    w, orchestrator = _watcher(store, _settings(store._agent_id), t0, send)
    await w.run_once(_past(t0))
    woken = verdict == "promise"
    assert len(await _dag_intentions(store)) == int(woken) and orchestrator.start_dag.await_count == int(woken)
    assert send.messages == [] if woken else row.label in send.messages[0]


@pytest.mark.postgres_only
async def test_a_gate_row_the_watchers_retry_calls_a_promise_is_woken_not_pinged(store):
    """Codex P2 on PR #1039: the wake-up chose its rows before the pick retried stage 2, so a row the retry then
    called a promise was pinged instead, and a pinged row is never a candidate again."""

    class Retry:
        calls = 0

        async def classify_now(self, row):
            Retry.calls += 1
            doc = {"verdict": "promise", "attempts": 1}
            await store.set_stage2(row.id, doc)
            return doc

    t0 = datetime.now(UTC)
    row = await _due_row(store, "orders", t0, detected_by="gate", evidence={"turn_kind": "interactive"})
    send = Send()
    settings = _settings(store._agent_id, promise_gate_classifier_enabled=True)
    w, orchestrator = _watcher(store, settings, t0, send, classifier=Retry())
    await w.run_once(_past(t0))
    assert Retry.calls == 1 and send.messages == []
    assert len(await _dag_intentions(store)) == 1 and orchestrator.start_dag.await_count == 1
    assert (await store.get(row.short_id)).status == "backed"


@pytest.mark.postgres_only
async def test_a_wake_up_waits_for_the_end_of_quiet_hours(store):
    t0 = datetime.now(UTC)
    await _due_row(store, "orders", t0)
    due = _past(t0)
    hour = due.astimezone(UTC).hour
    send = Send()
    quiet = _settings(store._agent_id, heartbeat_quiet_start=hour, heartbeat_quiet_end=(hour + 1) % 24)
    w, orchestrator = _watcher(store, quiet, t0, send)
    await w.run_once(due)
    assert await _dag_intentions(store) == [] and orchestrator.start_dag.await_count == 0 and send.messages == []
    w2, orchestrator2 = _watcher(store, _settings(store._agent_id), t0, send)  # quiet hours over
    await w2.run_once(due)
    assert len(await _dag_intentions(store)) == 1 and orchestrator2.start_dag.await_count == 1


@pytest.mark.postgres_only
async def test_the_daily_cap_is_counted_from_the_ledger(store):
    t0 = datetime.now(UTC)
    first = await _due_row(store, "orders", t0)
    second = await _due_row(store, "users", t0)
    send = Send()
    w, _ = _watcher(store, _settings(store._agent_id, promise_wake_max_per_day=1), t0, send)
    await w.run_once(_past(t0))
    assert len(await _dag_intentions(store)) == 1
    woken = [r for r in (await store.get(first.short_id), await store.get(second.short_id)) if r.status == "backed"]
    [message] = send.messages  # the row past the cap is reported instead
    assert len(woken) == 1 and woken[0].label not in message
    # A new watcher (a restart) the same day: the cap is the ledger's, so a third row is not woken.
    third = await _due_row(store, "items", t0)
    w2, _ = _watcher(store, _settings(store._agent_id, promise_wake_max_per_day=1), t0, send)
    await w2.run_once(_past(t0))
    assert len(await _dag_intentions(store)) == 1 and (await store.get(third.short_id)).status == "open"


@pytest.mark.postgres_only
@pytest.mark.parametrize("detected_by", ["tool", "gate"])
@pytest.mark.parametrize("turn_kind", ["continuation", "dag_node", "dag_summary", "heartbeat_triage", "mcp", None])
async def test_a_background_turns_row_is_neither_woken_nor_pinged(store, turn_kind, detected_by):
    """Only a chat turn with the owner makes a row that may wake: a continuation's plan step, a workflow step's (a
    wake-up's own work runs as dag_node and continuation) or a summary's is never woken, and gets no ping either."""
    t0 = datetime.now(UTC)
    evidence: dict[str, Any] = {"due_parsed": True, "stage2": {"verdict": "promise", "attempts": 1}}
    if turn_kind:
        evidence["turn_kind"] = turn_kind
    await _due_row(store, "orders", t0, detected_by=detected_by, evidence=evidence)
    send = Send()
    w, orchestrator = _watcher(store, _settings(store._agent_id), t0, send)
    await w.run_once(_past(t0))
    assert await _dag_intentions(store) == [] and orchestrator.start_dag.await_count == 0 and send.messages == []


@pytest.mark.postgres_only
async def test_with_no_cutoff_nothing_is_woken_or_pinged(store):
    """Fail closed: promise_watcher_since unset means no wake-up and no ping, even when run_once is called."""
    t0 = datetime.now(UTC)
    await _due_row(store, "orders", t0)
    settings = _settings(store._agent_id)
    send = Send()
    w = CommitmentWatcher(store, settings, send, started_at=t0)
    assert not w.start_checks()
    orchestrator = AsyncMock()
    from nous.dag.store import DAGStore

    w.set_dag(DAGStore(store._db, store._agent_id, settings), orchestrator)
    await w.run_once(_past(t0))
    assert await _dag_intentions(store) == [] and send.messages == [] and orchestrator.start_dag.await_count == 0


@pytest.mark.postgres_only
async def test_a_wake_up_whose_link_fails_is_cancelled_and_the_row_pinged(store, monkeypatch):
    t0 = datetime.now(UTC)
    row = await _due_row(store, "orders", t0)
    send = Send()
    w, orchestrator = _watcher(store, _settings(store._agent_id), t0, send)
    monkeypatch.setattr(store, "link_artifact", AsyncMock(return_value=None))
    await w.run_once(_past(t0))
    orchestrator.cancel_dag.assert_awaited_once()
    orchestrator.start_dag.assert_not_awaited()
    assert (await store.get(row.short_id)).evidence["wake"]["state"] == "failed"
    assert row.label in send.messages[0]


def test_only_real_promises_are_woken():
    def row(**over):
        base = dict(kind="action", detected_by="tool", stage2={})
        return SimpleNamespace(**{**base, **over})

    real = CommitmentWatcher._real_promise
    assert real(row()) and real(row(detected_by="gate", stage2={"verdict": "promise"}))
    assert not real(row(detected_by="gate")) and not real(row(detected_by="gate", stage2={"verdict": "error"}))
    assert not real(row(kind="awaiting_user"))


# ---- 2c. commitment_close --------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_commitment_close_needs_evidence_and_closes_once(store):
    from nous.api.tools import create_commitment_close_tool

    close = functools.partial(create_commitment_close_tool(store), _context_kind="interactive")
    now = datetime.now(UTC)
    row = await _commit_row(store, "orders", due=now + timedelta(hours=1), now=now)
    assert (await close(id=row.label, status="done", evidence="  "))["is_error"] is True
    assert (await store.get(row.short_id)).status == "open"
    ok = await close(id=row.label, status="done", evidence="counts posted in message 812")
    assert ok["is_error"] is False and "closed as done" in ok["content"][0]["text"]
    done = await store.get(row.short_id)
    assert (done.status, done.close_reason) == ("done", "agent_done")
    assert done.evidence["close"] == {"by": "agent", "evidence": "counts posted in message 812"}
    again = await close(id=row.label, status="dropped", evidence="no longer wanted")
    assert again["is_error"] is True and "already closed" in again["content"][0]["text"]
    dropped = await _commit_row(store, "users", due=now + timedelta(hours=1), now=now)
    await close(id=dropped.label, status="dropped", evidence="the owner did it by hand")
    assert (await store.get(dropped.short_id)).close_reason == "agent_drop"
    assert (await store.get(dropped.short_id)).status == "cancelled"
    other = functools.partial(
        create_commitment_close_tool(CommitmentStore(store._db, "someone-else")), _context_kind="interactive"
    )
    assert (await other(id=row.label, status="done", evidence="x"))["is_error"] is True
    assert (await close(id="nonsense", status="done", evidence="x"))["is_error"] is True


def test_commitment_close_is_offered_to_an_internal_only_workflow_step():
    from nous.api import tool_policy
    from nous.api.execution_context import ExecutionContext

    ctx = ExecutionContext(
        kind="dag_node", authority="internal_only", intention_id=uuid.uuid4(), root_intention_id=uuid.uuid4()
    )
    assert tool_policy.internal_only_allowed("commitment_close", ctx=ctx)


# ---- 4. migration 145 ------------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_migration_145_closes_the_open_rows_and_nothing_else(store):
    now = datetime.now(UTC)
    open_row = await _commit_row(store, "orders", due=now + timedelta(hours=1), now=now)
    new_row = await _commit_row(store, "carts", due=now + timedelta(hours=1), now=now)
    backed = await _commit_row(store, "users", due=now + timedelta(hours=1), now=now)
    await store.link_artifact(backed.short_id, "dag", "5c3cedb0")
    done = await _commit_row(store, "items", due=now + timedelta(hours=1), now=now)
    await store.mark(done.short_id, "done", close_reason="owner_done")
    async with store._db.session() as s:
        # Pin the creation times around the cutover (2026-12-09 UTC): a row the fixed gate wrote is never closed.
        cutover = datetime(2026, 12, 9, tzinfo=UTC)
        for row, at in ((open_row, cutover - timedelta(seconds=1)), (new_row, cutover)):
            await s.execute(
                text("UPDATE brain.commitments SET created_at = :at WHERE id = :id"),
                {"at": at, "id": row.id},
            )
        await s.execute(text(MIGRATION_145.read_text(encoding="utf-8")))
        rows = {
            r.short_id: (r.status, r.close_reason)
            for r in await s.execute(
                text("SELECT short_id, status, close_reason FROM brain.commitments WHERE agent_id = :a"),
                {"a": store._agent_id},
            )
        }
        await s.rollback()  # the shared test database's other rows stay as they were
    assert rows == {
        open_row.short_id: ("superseded", "from before the fix"),
        new_row.short_id: ("open", None),
        backed.short_id: ("backed", None),
        done.short_id: ("done", "owner_done"),
    }


def test_the_wake_origin_is_a_code_path_origin():
    assert intentions.ORIGIN_PROMISE_WAKE == "promise_wake"


@pytest.mark.postgres_only
async def test_a_commit_row_stores_its_turns_kind(store):
    from nous.api.tools import create_commit_tool

    commit = create_commit_tool(store)
    await commit(what="Rebuild the orders index", due="in 2 hours", _turn_id="t1", _context_kind="interactive")
    await commit(what="Rebuild the users index", due="in 2 hours", _turn_id="t2")
    async with store._db.session() as s:
        kinds = dict(
            (
                await s.execute(
                    text("SELECT what, evidence ->> 'turn_kind' FROM brain.commitments WHERE agent_id = :a"),
                    {"a": store._agent_id},
                )
            ).all()
        )
    assert kinds == {"Rebuild the orders index": "interactive", "Rebuild the users index": None}


@pytest.mark.postgres_only
@pytest.mark.parametrize("link_fails", [False, True])
async def test_a_wake_up_with_the_real_orchestrator(store, monkeypatch, link_fails):
    """The orchestrator's real start_dag and cancel_dag take the watcher's calls (the other tests use a mock)."""
    from unittest.mock import MagicMock

    from nous.dag.orchestrator import DAGOrchestrator
    from nous.dag.store import DAGStore

    t0 = datetime.now(UTC)
    row = await _due_row(store, "orders", t0)
    settings = _settings(store._agent_id)
    w, _ = _watcher(store, settings, t0)
    dag_store = DAGStore(store._db, store._agent_id, settings)
    orchestrator = DAGOrchestrator(
        store=dag_store, subtask_mgr=AsyncMock(), dynamic_loader=MagicMock(), settings=settings
    )
    w.set_dag(dag_store, orchestrator)
    if link_fails:
        monkeypatch.setattr(store, "link_artifact", AsyncMock(return_value=None))
    await w.run_once(_past(t0))
    [intention] = await _dag_intentions(store)
    dag = await dag_store.get_dag(uuid.UUID(intention.source_id))
    assert dag.status == ("cancelled" if link_fails else "running")
    assert (await store.get(row.short_id)).evidence["wake"]["state"] == ("failed" if link_fails else "started")


@pytest.mark.postgres_only
async def test_the_commit_call_is_given_its_turns_kind(store):
    """The dispatcher fills _context_kind from the execution context, so a wake-up's own rows are never woken."""
    from nous.api.execution_context import ExecutionContext
    from nous.api.tools import ToolDispatcher, register_commit_tool

    d = ToolDispatcher()
    register_commit_tool(d, store)
    ctx = ExecutionContext(
        kind="dag_node", authority="internal_only", intention_id=uuid.uuid4(), root_intention_id=uuid.uuid4()
    )
    text_, is_error = await d.dispatch(
        "commit", {"what": "Rebuild the orders index", "due": "in 2 hours"}, session_id="s", context=ctx
    )
    assert not is_error, text_
    async with store._db.session() as s:
        stored = (
            await s.execute(
                text("SELECT evidence ->> 'turn_kind' FROM brain.commitments WHERE agent_id = :a"),
                {"a": store._agent_id},
            )
        ).scalar_one()
    assert stored == "dag_node"


@pytest.mark.postgres_only
@pytest.mark.parametrize("modes", [("off", "off"), ("enforce", "enforce")])
async def test_an_outward_action_of_the_wake_ups_work_is_never_run_and_goes_to_the_owner_as_a_proposal(store, modes):
    """The wake-up's node runs under its intention (internal_only): a send_email it calls is refused whatever the
    modes say and never reaches the tool; its result goes to a continuation (wake policy 'continue'), the turn that
    is offered propose_action, which stages the call for the owner's yes instead of running it."""
    from test_runner_authorization import _run_loop, _runner, _tool_calls_then_done_with

    from nous.api import tool_policy
    from nous.api.execution_context import ExecutionContext

    t0 = datetime.now(UTC)
    await _due_row(store, "orders", t0)
    w, _ = _watcher(store, _settings(store._agent_id), t0)
    await w.run_once(_past(t0))
    [wake] = await _dag_intentions(store)
    node = ExecutionContext(
        kind="dag_node",
        session_id="wake-node",
        authority=wake.authority,
        intention_id=wake.id,
        root_intention_id=wake.root_id,
    )
    r, d = _runner(
        ["recall_deep", "send_email", "commitment_close"],
        tool_offered_set_enforcement_mode=modes[0],
        tool_context_policy_mode=modes[1],
    )
    r._call_api = _tool_calls_then_done_with(
        "send_email", {"to": "a@example.com", "subject": "s", "body": "b"}, times=1
    )
    _text, results, _usage, _thinking = await _run_loop(r, is_background=True, context=node)
    assert d.calls == [] and "is not allowed in this turn" in (results[0].error or "")
    assert wake.wake_policy == "continue" and "propose_action" in tool_policy.INTERNAL_ONLY_EXTRA_TOOLS
    assert not tool_policy.internal_only_allowed("send_email", ctx=node)
    assert tool_policy.internal_only_allowed("commitment_close", ctx=node)


@pytest.mark.postgres_only
async def test_outside_the_owners_chat_commitment_close_reaches_only_its_own_lineages_rows(store):
    """Background work (a goal, a schedule, a page with injected text) must not close the owner's promises: a turn
    that is not interactive closes only a row of its lineage, the wake-up's own row or one it recorded itself."""
    from nous.api.execution_context import ExecutionContext
    from nous.api.tools import ToolDispatcher, register_commit_tool

    t0 = datetime.now(UTC)
    woken = await _due_row(store, "orders", t0)
    other = await _due_row(store, "users", t0)
    w, _ = _watcher(store, _settings(store._agent_id), t0)
    await w.run_once(_past(t0))  # both woken: other belongs to a DAG of another lineage
    dag_id = (await store.get(woken.short_id)).artifact_id
    [wake] = [i for i in await _dag_intentions(store) if i.source_id == dag_id]
    d = ToolDispatcher()
    register_commit_tool(d, store)
    node = ExecutionContext(
        kind="dag_node", session_id="n", authority="internal_only", intention_id=wake.id, root_intention_id=wake.root_id
    )

    async def close(label: str, ctx: ExecutionContext) -> tuple[str, bool]:
        return await d.dispatch(
            "commitment_close",
            {"id": label, "status": "done", "evidence": "counts posted"},
            session_id="n",
            context=ctx,
        )

    text_, is_error = await close(other.label, node)
    assert is_error and "not this work's commitment" in text_ and (await store.get(other.short_id)).status == "backed"
    schedule = ExecutionContext(kind="scheduled", session_id="sch")
    assert (await close(other.label, schedule))[1] is True
    assert (await close(woken.label, node))[1] is False and (await store.get(woken.short_id)).status == "done"
    text_, is_error = await d.dispatch(
        "commit", {"what": "Post the orders counts to the owner", "due": "in 2 hours"}, session_id="n", context=node
    )
    assert not is_error, text_
    own = re.search(r"C-\d+", text_).group(0)  # "Commitment C-0003 recorded: ..."
    assert (await close(own, node))[1] is False
    assert (await close(other.label, ExecutionContext(kind="interactive", session_id="chat")))[1] is False
