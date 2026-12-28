"""F111 dashboard: runtime readiness, the watched population and live settings."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text
from starlette.applications import Starlette
from test_promise_wake import Send, _due_row, _past, _settings, _watcher, store  # noqa: F401
from test_settings_store import _store, agent_id, cleanup  # noqa: F401

from nous.api.commitment_routes import build_commitment_routes, runtime_status
from nous.api.tools import create_commit_tool
from nous.autonomy.store import AutonomyRefused
from nous.brain.commitments import CommitmentStore
from nous.cognitive.promise_gate import PromiseGate
from nous.heartbeat.commitment_watcher import CommitmentWatcher

NOW = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)


def wired(*, with_updates=False):
    settings = _settings(
        "status",
        autonomy_settings_enabled=True,
        promise_watcher_enabled=True,
        promise_gate_classifier_enabled=True,
        promise_watcher_since=NOW.isoformat(),
        telegram_bot_token="private-token",
        telegram_chat_id="private-chat",
        owner_route_secret_sha256=hashlib.sha256(b"owner-test").hexdigest(),
    )
    watcher = CommitmentWatcher(None, settings, Send(), classifier=object(), started_at=NOW, with_updates=with_updates)
    watcher.set_dag(object(), object())
    assert watcher.start_checks()
    watcher.note_tick(NOW)
    return settings, SimpleNamespace(is_running=True, commitment_watcher=watcher)


@pytest.mark.parametrize(
    ("key", "field", "value", "can_act"),
    [
        ("dashboard", "autonomy_settings_enabled", False, True),  # synthetic: switch still on
        ("heartbeat", "is_running", False, False),
        ("watcher_enabled", "promise_watcher_enabled", False, False),
        ("watcher_enabled", "promise_watcher_since", "yesterday", False),
        ("telegram", "telegram_bot_token", "", False),
        ("telegram", "telegram_chat_id", "", False),
        ("watcher_running", "active", False, False),
        ("detection", "promise_gate_enabled", False, True),
        ("detection", "promise_gate_mode", "off", True),
        ("classification", "promise_gate_classifier_enabled", False, True),
        ("dag_wired", "_dag_store", None, False),
        ("result_inbox", "result_inbox_enabled", False, False),
        ("intentions", "intentions_enabled", False, False),
        ("continuation", "continuation_enabled", False, False),
        ("wake_mode", "_promise_wake_mode", "off", False),
        ("wake_limit", "promise_wake_max_per_day", 0, False),
    ],
)
def test_each_status_check(key, field, value, can_act):
    settings, hb = wired()
    target = hb if field == "is_running" else hb.commitment_watcher if field in ("active", "_dag_store") else settings
    setattr(target, field, value)
    result = runtime_status(settings, hb, NOW)
    [failed] = [check for check in result["checks"] if not check["ok"]]
    assert failed["key"] == key and failed["fix"]
    assert result["can_act"] is can_act


def test_app_updates_are_a_delivery_route_for_the_watcher():
    settings, hb = wired(with_updates=True)
    settings.telegram_chat_id = settings.telegram_bot_token = None
    settings.companion_chat_enabled = True
    assert runtime_status(settings, hb, NOW)["can_act"]
    settings.companion_chat_enabled = False
    assert not runtime_status(settings, hb, NOW)["can_act"]


def test_no_watcher_and_stalled_watcher():
    settings, hb = wired()
    missing = runtime_status(settings, None, NOW)
    assert not missing["can_act"] and missing["last_check_at"] is None and missing["next_check_at"] is None
    assert all(not row["ok"] and row["detail"] for row in missing["checks"][2:5])
    after = NOW + timedelta(seconds=3 * settings.promise_watcher_interval_seconds + 1)
    assert not runtime_status(settings, hb, after)["can_act"]
    assert hb.commitment_watcher.dead_man_line(after)
    assert not runtime_status(settings, hb, after)["can_act"]


@pytest.mark.postgres_only
async def test_status_is_an_owner_read(db):
    settings, hb = wired()
    now = datetime.now(UTC)
    hb.commitment_watcher.note_tick(now)
    app = Starlette(routes=build_commitment_routes(database=db, settings=settings, heartbeat_runner=hb))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/commitments/status")).status_code == 403
        response = await client.get("/commitments/status", headers={"X-Nous-Owner-Secret": "owner-test"})
    assert response.status_code == 200
    assert "private-" not in response.text and "owner-test" not in response.text
    body = response.json()
    assert all(check["ok"] for check in body["checks"]) and body["can_act"]
    assert body["last_check_at"] == now.isoformat()
    assert body["next_check_at"] == (now + timedelta(seconds=settings.promise_watcher_interval_seconds)).isoformat()
    assert not body["reports"]["on"] and body["reports"]["since"] is None
    assert body["wakes_today"] == 0 and body["wakes_limit"] == 5 and not body["in_quiet_hours"]


@pytest.mark.postgres_only
async def test_counts_share_the_watch_filter_and_exclude_background_work(store):  # noqa: F811
    t0 = datetime.now(UTC)
    now, since = _past(t0), t0 - timedelta(minutes=1)
    dags = [await _due_row(store, name, t0) for name in ("pending", "completed", "failed")]
    watcher, _ = _watcher(store, _settings(store._agent_id), t0)
    await watcher.run_once(now)
    async with store._db.session() as s:
        for row, state in zip(dags, ("pending", "completed", "failed"), strict=True):
            current = await store.get(row.short_id)
            await s.execute(
                text("UPDATE nous_system.execution_dags SET status=:s WHERE CAST(id AS TEXT)=:d"),
                {"d": current.artifact_id, "s": state},
            )
        await s.commit()
    await _due_row(store, "waiting", t0, kind="awaiting_user")
    await _due_row(store, "future", now)
    await _due_row(store, "unhandled", t0, status="proposed")
    await _due_row(store, "background", t0, evidence={"turn_kind": "scheduled"})
    covered = await _due_row(store, "covered", t0)
    await store.record_watch(covered.id, {"suppressed_by": "old"})
    rejected = await _due_row(store, "rejected", t0)
    await store.set_stage2(rejected.id, {"verdict": "not_promise"})
    reminded = await _due_row(store, "reminded", t0)
    await store.claim_for_ping([reminded.id], "fake", now)
    done = await _due_row(store, "done", t0)
    await store.mark(done.short_id, "done", close_reason="owner_done")

    async def counts_since(cutoff):
        return (await store.status_snapshot(now, cutoff, reports_on=False))["counts"]

    counts = await counts_since(since)
    assert counts["overdue_unhandled"] == len(await store.list_watchable(now, since)) == 1
    assert counts == dict(
        waiting_on_you=1,
        not_due=1,
        overdue_unhandled=1,
        covered=1,
        woken_running=1,
        woken_done=1,
        woken_failed=1,
        reminded=1,
        closed_30d={"owner_done": 1},
        background=1,
        work_ended=0,
    )
    assert not any((await counts_since(now)).values())
    assert not any((await counts_since(None)).values())


@pytest.mark.postgres_only
async def test_live_changes_reach_already_constructed_readers(db, agent_id, cleanup):  # noqa: F811
    settings, controls = await _store(db, agent_id)
    ledger = CommitmentStore(db, agent_id)
    gate = PromiseGate(ledger, settings)
    commit = create_commit_tool(ledger, settings=settings)
    watcher = CommitmentWatcher(ledger, settings, Send())
    controls.on_apply("promise_watcher_interval_seconds", watcher.interval_changed)
    watcher.active = True
    watcher.note_tick(datetime.now(UTC) - timedelta(seconds=240))
    try:
        for key, value in {
            "promise_gate_default_due_minutes": 35,
            "promise_gate_grace_seconds": 13,
            "promise_gate_classifier_model": "claude-test-model",
            "promise_watcher_interval_seconds": 60,
            "promise_watcher_max_items": 50,
        }.items():
            await controls.set_setting(key, value, "owner")
            assert getattr(settings, key) == value
        assert watcher.interval_seconds == 60 and watcher.dead_man_line() is None
        with pytest.raises(AutonomyRefused):
            await controls.set_setting("promise_gate_classifier_model", "other-model", "owner")
        result = await gate.run(
            "I'll fix the flaky importer later.",
            [],
            path="stream",
            session_id="x",
            turn_id="1",
            context_kind="interactive",
            now=NOW,
        )
        detected = await ledger.get(int(result.labels[0].split("-")[1]))
        assert detected.due_at == NOW + timedelta(minutes=35) and detected.grace_seconds == 13
        await commit(what="post the counts", due="in 2 hours", _turn_number=2, _context_kind="interactive")
        async with db.session() as session:
            assert (
                await session.scalar(
                    text("SELECT grace_seconds FROM brain.commitments WHERE agent_id=:a AND detected_by='tool'"),
                    {"a": agent_id},
                )
                == 13
            )
    finally:
        await controls.close()
        async with db.session() as session:
            for table in ("brain.commitments", "nous_system.promise_gate_log"):
                await session.execute(text(f"DELETE FROM {table} WHERE agent_id=:a"), {"a": agent_id})
            await session.commit()


async def test_changing_interval_reschedules_a_sleeping_watcher():
    settings, hb = wired()
    watcher = hb.commitment_watcher
    task = asyncio.create_task(watcher.wait_until_due())
    await asyncio.sleep(0.01)
    settings.promise_watcher_interval_seconds = 0
    watcher.interval_changed(settings, 300, 0)
    await asyncio.wait_for(task, timeout=1)
