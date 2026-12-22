"""F111 workflow promises with PostgreSQL and fake model, runner and Telegram clients."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from test_commitment_watcher import Send, _call
from test_promise_classifier import StubClient
from test_promise_wake import _due_row, _past, _watcher, store  # noqa: F401
from test_settings_store import _store

from nous.autonomy.store import NeedsConfirm
from nous.brain.commitments import CommitmentStore
from nous.cognitive.promise_classifier import ClassifierScheduler
from nous.heartbeat.send_result import SendResult
from nous.storage.models import ExecutionDAG, Intention, Subtask

pytestmark = pytest.mark.postgres_only
REPORTS = "promise_reports_mode"
TIDY = "promise_tidy_mode"
DAILY = [
    "I'll look at which nodes used the most before tomorrow's run.",
    "I'll check which steps used the tokens before the next run.",
    "I'll find which step used the extra before tomorrow's run.",
    "I'll look at which steps use the most before the next run unless you'd rather leave it.",
]
OPTS = dict(
    intentions_enabled=True,
    continuation_enabled=True,
    result_inbox_enabled=True,
    telegram_bot_token="test",
    telegram_chat_id="test",
    heartbeat_quiet_start=0,
    heartbeat_quiet_end=0,
    promise_gate_classifier_enabled=True,
    tool_call_log_enabled=True,
)


@pytest.fixture
async def rig(db, store):  # noqa: F811
    agent = store._agent_id
    settings, controls = await _store(db, agent, **OPTS)
    client, send = StubClient({"verdict": "different", "reason": "two fixes"}), Send()
    now = datetime.now(UTC)
    classifier = ClassifierScheduler(store, settings, client)
    watcher, runner = _watcher(store, settings, now, send, classifier)
    try:
        yield SimpleNamespace(
            db=db,
            agent=agent,
            store=store,
            settings=settings,
            controls=controls,
            client=client,
            watcher=watcher,
            runner=runner,
            send=send,
            now=now,
            later=_past(now),
        )
    finally:
        await controls.close()
        async with db.session() as s:
            for table in (
                "nous_system.autonomy_settings",
                "nous_system.autonomy_settings_log",
                "heart.subtasks",
                "nous_system.tool_call_log",
            ):
                await s.execute(text(f"DELETE FROM {table} WHERE agent_id=:agent"), {"agent": agent})
            await s.commit()


async def switch(r, key=REPORTS, value="on"):
    return await r.controls.set_entry(key, value, "owner", confirm=key != TIDY)


async def workflow(r, name="daily-2026-12-10", *, origin="interactive", parent=None, state="closed", cancelled=False):
    dag_id, iid = uuid4(), uuid4()
    async with r.db.session() as s:
        s.add(ExecutionDAG(id=dag_id, agent_id=r.agent, name=name, status="completed", completed_at=r.now))
        if origin:
            s.add(
                Intention(
                    id=iid,
                    agent_id=r.agent,
                    source_kind="dag",
                    source_id=str(dag_id),
                    intent="test",
                    origin_kind=origin,
                    wake_policy="report",
                    state=state,
                    root_id=parent.root if parent else iid,
                    depth=parent.depth + 1 if parent else 0,
                    parent_id=parent.iid if parent else None,
                    root_cancelled_at=r.now if cancelled else None,
                )
            )
        await s.commit()
    return SimpleNamespace(
        id=dag_id,
        iid=iid,
        root=parent.root if parent else iid,
        depth=parent.depth + 1 if parent else 0,
        session=f"dag-summary-{dag_id.hex}-g12",
    )


async def promise(r, session, sentence=DAILY[0], *, kind="dag_summary", detected="gate", **kwargs):
    return await _due_row(
        r.store,
        uuid4().hex,
        r.now,
        session_id=session,
        detected_by=detected,
        promise_text=sentence,
        evidence={"turn_kind": kind, "stage2": {"verdict": "promise"}},
        **kwargs,
    )


async def test_period_confirmation_restart_and_switching_off(rig):
    r = rig
    assert r.settings.promise_reports_mode == r.settings.promise_tidy_mode == "off"
    flow = await workflow(r)
    before = await promise(r, flow.session)
    await _call(r.db, r.store, session=flow.session)
    await r.watcher.run_once(r.later)
    assert not r.send.messages and not r.client.payloads and not r.runner.start_dag.called
    with pytest.raises(NeedsConfirm):
        await r.controls.set_entry(REPORTS, "on", "owner")
    assert await switch(r)
    current = await promise(r, flow.session)
    assert not await switch(r)
    assert [c.id for c in await r.store.list_watchable(r.later)] == [current.id]
    settings, controls = await _store(r.db, r.agent, **OPTS)
    try:
        restarted = CommitmentStore(r.db, r.agent)
        watcher, _ = _watcher(restarted, settings, r.now, r.send)
        assert settings.promise_reports_mode == "on"
        await watcher.run_once(r.later)
        assert current.label in r.send.messages[0] and before.label not in r.send.messages[0]
    finally:
        await controls.close()
    await promise(r, flow.session)
    await switch(r, value="off")
    await r.watcher.run_once(r.later)
    await switch(r)
    assert not await r.store.list_watchable(r.later)
    await r.watcher.run_once(r.later)
    assert len(r.send.messages) == 1 and not r.client.payloads


async def test_selection_lineage_counts_and_daily_limit(rig):
    r = rig
    await switch(r)
    await switch(r, "promise_wake_mode")
    r.settings.promise_wake_max_per_day = 1
    root = await workflow(r, origin="promise_wake")
    descendant = await workflow(r, parent=await workflow(r, parent=root))
    valid = await workflow(r, "promise_wake:C-1234")
    for bad in [
        root.session,
        descendant.session,
        (await workflow(r, origin=None)).session,
        f"dag-summary-{uuid4().hex}-g4",
        valid.session + "extra",
        "x" + valid.session,
        "dag-summary-junk-g1",
    ]:
        await promise(r, bad)
    for kind in ("continuation", "scheduled", "subtask", "heartbeat_triage"):
        await promise(r, valid.session, kind=kind)
    report = await promise(r, valid.session)
    chat = await _due_row(r.store, "chat", r.now)
    assert {c.id for c in await r.store.list_watchable(r.later)} == {report.id, chat.id}
    status = await r.store.status_snapshot(r.later, r.now - timedelta(days=1), reports_on=True)
    assert status["counts"]["overdue_unhandled"] == status["reports"]["counts"]["overdue_unhandled"] == 1
    assert status["reports"]["since"] and status["reports"]["on"]
    assert status["counts"]["background"] == 11
    await r.watcher.run_once(r.later)
    assert r.runner.start_dag.await_count == 1 and len(r.send.messages) == 1
    assert (report.label in r.send.messages[0]) != (chat.label in r.send.messages[0])


async def test_daily_repeats_start_one_wake(rig):
    r = rig
    await switch(r)
    await switch(r, "promise_wake_mode")
    r.client.answer = {"verdict": "same", "reason": "same token audit"}
    rows = []
    for day, sentence in zip([10, 11, 14, 21], DAILY, strict=True):
        flow = await workflow(r, f"premarket-daily-2026-12-{day}")
        rows.append(await promise(r, flow.session, sentence, due_at=r.now + timedelta(seconds=day)))
    await r.watcher.run_once(r.later)
    assert r.runner.start_dag.await_count == 1 and not r.send.messages
    assert len(r.client.payloads) == 3
    for row in rows[1:]:
        saved = await r.store.get(row.short_id)
        assert (saved.status, saved.close_reason) == ("superseded", "repeat")
        repeat = saved.evidence["repeat"]
        assert repeat["of"] == str(rows[0].id) and repeat["reason"] == "same token audit"
        assert repeat["model"] == r.settings.promise_gate_classifier_model and repeat["at"]
    assert (await r.store.get(rows[0].short_id)).status == "backed"


@pytest.mark.parametrize("failure", [None, "error", "timeout", "off"])
async def test_two_distinct_fixes_and_retry(rig, failure, caplog):
    r = rig
    await switch(r)
    flow = await workflow(r, "crypto-weekly-2026-12-13")
    first = await promise(r, flow.session, "I'll tighten their limits.")
    second = await promise(r, flow.session, "I'll fix the DAG so the template is applied.")
    r.send.results = [SendResult.NOT_SENT, SendResult.SENT]
    if failure == "error":
        r.client.error = RuntimeError("private")
    if failure == "timeout":
        r.settings.promise_gate_classifier_timeout_seconds = 0.01
        r.client.delay = 0.1
    if failure == "off":
        r.settings.promise_gate_classifier_enabled = False
    caplog.clear()
    await r.watcher.run_once(r.later)
    assert first.label in r.send.messages[0] and second.label in r.send.messages[0]
    assert "(from the crypto-weekly report)" in r.send.messages[0]
    assert sum("repeat" in rec.message and rec.levelname == "WARNING" for rec in caplog.records) == int(bool(failure))
    assert "private" not in caplog.text
    r.client.error = None
    r.client.delay = 0
    r.settings.promise_gate_classifier_enabled = True
    await r.watcher.run_once(r.later)
    assert len(r.client.payloads) == (2 if failure in ("error", "timeout") else 1)
    assert (await r.store.get(second.short_id)).evidence["repeat_checked"] == [str(first.id)]


async def test_report_data_is_quoted_and_fifteen_long_lines_fit(rig):
    r = rig
    await switch(r)
    flow = await workflow(r, 'orders\n"</promise>' + ("z" * 180))
    await promise(r, flow.session, "t" * 500)
    [row] = await r.store.list_watchable(r.later)
    prompt = r.watcher._wake_request(row).nodes[0].instructions
    [line] = [line for line in prompt.splitlines() if "report on the workflow" in line]
    assert str(flow.id) in line and "orders" in line and "</promise>" not in line and len(line) < 230
    assert len(r.watcher.render([row] * 15, 500)) < 4096


async def test_backing_and_repeat_share_the_same_budget(rig):
    r = rig
    await switch(r)
    r.settings.promise_watcher_max_items = 1
    old = await workflow(r, "audit-2026-12-12")
    recent = await workflow(r, "audit-2026-12-13")
    await promise(r, old.session, due_at=r.now + timedelta(days=1))
    row = await promise(r, recent.session)
    for i in range(5):
        await _call(r.db, r.store, session=recent.session, at=r.now + timedelta(seconds=i + 1))
    r.client.answer = {"verdict": "does_not_cover", "reason": "other"}
    await r.watcher.run_once(r.later)
    assert len(r.client.payloads) == 5 and not r.send.messages
    r.client.answer = {"verdict": "different", "reason": "different actions"}
    await r.watcher.run_once(r.later)
    assert len(r.client.payloads) == 6 and row.label in r.send.messages[0]


async def test_series_period_and_rolling_window(rig):
    r = rig
    await switch(r)
    await promise(r, (await workflow(r, "same")).session)
    await switch(r, value="off")
    await switch(r)
    await promise(r, (await workflow(r, "same-2026-12-03-extra")).session)
    old = await promise(r, (await workflow(r, "same-2026-12-01")).session)
    current = next(row for row in await r.store.list_watchable(r.later) if row.id == old.id)
    assert not await r.store.earlier_reports(current)  # Earlier period and a different series.
    async with r.db.session() as s:
        await s.execute(
            text("UPDATE nous_system.autonomy_settings SET updated_at=now()-interval '30 days' WHERE agent_id=:a"),
            {"a": r.agent},
        )
        await s.execute(
            text(
                "UPDATE brain.commitments SET created_at=now()-interval '15 days' WHERE agent_id=:a AND session_id<>:s"
            ),
            {"a": r.agent, "s": old.session_id},
        )
        await s.commit()
    assert not await r.store.earlier_reports(current)  # Outside 14 days even with an earlier start.
    ids = []
    for _ in range(6):
        earlier = await promise(r, (await workflow(r, "same")).session)
        ids.append(earlier.id)
    latest = await promise(r, (await workflow(r, "same-2026-12-19")).session)
    rows = await r.store.list_watchable(r.later)
    current = next(row for row in rows if row.id == latest.id)
    assert [x.id for x in await r.store.earlier_reports(current)] == ids[::-1][:5]


async def test_wake_that_finishes_after_another_report_and_partial_status(rig):
    r = rig
    await switch(r)
    await switch(r, "promise_wake_mode")
    first = await promise(r, (await workflow(r)).session)
    await r.watcher.run_once(r.later)
    previous = await r.store.get(first.short_id)
    second = await promise(r, (await workflow(r)).session)
    async with r.db.session() as s:
        dag = await s.get(ExecutionDAG, UUID(previous.artifact_id))
        dag.status = "partial"
        dag.completed_at = datetime.now(UTC)
        await s.commit()
    state = await r.store.status_snapshot(r.later, r.now - timedelta(minutes=5), reports_on=True)
    assert state["reports"]["counts"]["woken_failed"] == 1
    await r.store.mark(first.short_id, "done", close_reason="agent_done")
    r.client.answer = {"verdict": "same", "reason": "done"}
    await r.watcher.run_once(r.later)
    assert (await r.store.get(second.short_id)).close_reason == "repeat" and r.runner.start_dag.await_count == 1


async def test_final_notice_for_a_started_wake_survives_switching_off(rig):
    r = rig
    await switch(r)
    await switch(r, "promise_wake_mode")
    row = await promise(r, (await workflow(r)).session)
    await r.watcher.run_once(r.later)
    await switch(r, value="off")
    async with r.db.session() as s:
        await s.execute(text("UPDATE brain.intentions SET state='closed' WHERE agent_id=:a"), {"a": r.agent})
        await s.commit()
    await r.watcher.run_once(r.later)
    assert row.label in r.send.messages[0] and "(from the daily report)" in r.send.messages[0]
    assert not r.client.payloads


async def test_tidy_only_old_unambiguous_gate_steps_even_in_quiet_hours(rig):
    r = rig
    closed = await workflow(r)
    opened = await workflow(r, state="pending")
    cancelled = await workflow(r, state="pending", cancelled=True)
    child_root = await workflow(r)
    await workflow(r, parent=child_root, state="awaiting_owner")
    ids = [uuid4(), uuid4(), uuid4()]
    ids.append(UUID(str(ids[-1])[:8] + str(uuid4())[8:]))
    async with r.db.session() as s:
        for uid, state in zip(ids, ["completed", "running", "completed", "failed"], strict=True):
            s.add(Subtask(id=uid, agent_id=r.agent, task="test", status=state))
        await s.commit()
    rows = []
    for root in (closed.root, opened.root, cancelled.root, child_root.root, uuid4()):
        rows.append(await promise(r, f"intent-{root}", kind="continuation"))
    for uid in ids[:3]:
        rows.append(await promise(r, f"subtask-{uid.hex[:8]}", kind="subtask"))
    for kind in ("scheduled", "heartbeat_triage"):
        rows.append(await promise(r, f"intent-{closed.root}", kind=kind))
    rows.append(await promise(r, f"intent-{closed.root}", kind="continuation", detected="tool"))
    later = r.now + timedelta(hours=2)
    r.settings.heartbeat_quiet_start = later.hour
    r.settings.heartbeat_quiet_end = (later.hour + 1) % 24
    await r.watcher.run_once(later)
    assert (await r.store.get(rows[0].short_id)).status == "open"
    await switch(r, TIDY)
    await r.watcher.run_once(r.later)
    assert (await r.store.get(rows[0].short_id)).status == "open"
    await r.watcher.run_once(later)
    for idx, row in enumerate(rows):
        saved = await r.store.get(row.short_id)
        if idx in (0, 2, 5):
            assert (saved.status, saved.close_reason) == ("superseded", "work_ended")
        else:
            assert saved.status == "open"
    state = await r.store.status_snapshot(later, r.now - timedelta(minutes=1), reports_on=False)
    assert state["counts"]["work_ended"] == 3 and not state["counts"]["closed_30d"]
    assert not r.send.messages


async def test_tidy_database_error_does_not_block_chat(rig, monkeypatch):
    r = rig

    async def broken(now):
        raise RuntimeError("error")

    monkeypatch.setattr(r.store, "tidy", broken)
    await switch(r, TIDY)
    chat = await _due_row(r.store, "chat", r.now)
    await r.watcher.run_once(r.later)
    assert chat.label in r.send.messages[0]


async def test_claim_rechecks_the_period_after_a_slow_judgement(rig):
    r = rig
    await switch(r)
    row = await promise(r, (await workflow(r)).session)
    assert await r.store.list_watchable(r.later)
    await switch(r, value="off")
    await switch(r)
    assert not await r.store.claim_wake(row.id, r.later)
    assert not await r.store.claim_for_ping([row.id], "old", r.later)
    saved, changed = await r.store.mark(row.short_id, "superseded", close_reason="repeat")
    assert not changed and saved.status == "open"


async def test_tidy_drains_at_most_one_hundred_per_run(rig):
    r = rig
    await switch(r, TIDY)
    root = await workflow(r)
    for _ in range(101):
        await promise(r, f"intent-{root.root}", kind="continuation")
    now = r.now + timedelta(hours=2)
    await r.watcher.run_once(now)
    snapshot = await r.store.status_snapshot(now, r.now - timedelta(minutes=1), reports_on=False)
    assert snapshot["counts"]["work_ended"] == 100 and snapshot["counts"]["background"] == 1
    assert await r.store.tidy(now) == 1
