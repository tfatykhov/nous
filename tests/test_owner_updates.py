"""Delivery, privacy and read state through the real owners' routes and database."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from test_entry_gate_routes import _send
from test_owner_chat_whole import HEADERS, World

from nous.a2ui.push import PushService
from nous.brain import continuation
from nous.dag.delivery import DAGResultDelivery
from nous.handlers.continuation_publisher import OwnerPublisher
from nous.handlers.subtask_worker import SubtaskWorkerPool
from nous.heart.owner_updates import OwnerUpdates
from nous.heartbeat.dynamic import DynamicCheck
from nous.heartbeat.runner import HeartbeatRunner
from nous.heartbeat.send_result import SendResult
from nous.storage.models import (
    A2uiDevice,
    A2uiPushInstallation,
    ExecutionDAG,
    Intention,
    OwnerUpdate,
    ResultInbox,
    Subtask,
)

pytestmark = pytest.mark.postgres_only


@pytest.fixture
async def feed(db):
    w = World(db)
    cfg = w.settings
    # drain() waits for every task. Only the quiet-hours tests should schedule a morning wake-up.
    cfg.heartbeat_quiet_start = cfg.heartbeat_quiet_end
    cfg.telegram_bot_token = None
    cfg.intentions_enabled = cfg.continuation_enabled = True
    updates = OwnerUpdates(db, cfg)
    updates.chat = w.app.state.owner_chat
    http = MagicMock()
    http.post = AsyncMock(
        return_value=SimpleNamespace(status_code=200, json=lambda: {"result": {"message_id": 12}, "ok": True})
    )
    w.http = http
    w.updates = updates
    w.pool = SubtaskWorkerPool(None, SimpleNamespace(), cfg, http_client=http, updates=updates)
    w.dags = DAGResultDelivery(cfg, agent_id=cfg.agent_id, http=http, updates=updates)
    w.hb = HeartbeatRunner(cfg, None, None, None, None, None, http, updates=updates)
    w.publisher = OwnerPublisher(database=db, settings=cfg, http_client=http)
    yield w
    await updates.close()
    await updates.chat.close()
    db.session_factory.configure(info={})


async def drain(w):
    if w.updates._tasks:
        await asyncio.gather(*w.updates._tasks)


async def rows(w):
    await drain(w)
    async with w.db.session() as s:
        return (
            await s.scalars(
                select(OwnerUpdate).where(OwnerUpdate.agent_id == w.settings.agent_id).order_by(OwnerUpdate.id)
            )
        ).all()


async def api(w, path, data=None, code=200):
    response = await _send(w.app, "GET" if data is None else "POST", path, headers=HEADERS, json=data)
    assert response.status_code == code, response.text
    return response.json()


def task(session=None):
    return Subtask(id=uuid4(), task="Review garden\n" + "details " * 100, notify=True, parent_session_id=session)


def dag():
    return ExecutionDAG(id=uuid4(), name="Weekly totals", delivery_generation=1, status="completed", source="schedule")


async def report(w, *, source=None, kind="REPORT", channel="telegram:4242", intention=None, delay=0):
    async with w.db.session() as s:
        key = await continuation.insert_inbox_row(
            s,
            w.settings.agent_id,
            source_kind=continuation.SOURCE_INTENTION_REPORT,
            source_id=source or uuid4(),
            msg_type=kind,
            channel=channel,
            title="Garden",
            body="Ready",
            intention_id=intention,
            push_after=datetime.now(UTC) + timedelta(seconds=delay),
        )
        await s.commit()
        await s.commit()  # a reused session must not announce the same insert twice
        return key


@pytest.mark.parametrize("delivery", ["missing", "failed", "normal"])
async def test_senders_store_once_even_when_telegram_unavailable(feed, delivery):
    w = feed
    if delivery != "missing":
        w.settings.telegram_bot_token = "test"
    if delivery == "failed":
        w.http.post.side_effect = OSError
    t, d, source = task(), dag(), uuid4()
    body = "Long report " * 600
    for _ in range(2):
        await w.pool._notify_telegram(t, result=body)
        await w.pool._notify_telegram(t, error="Frozen")
        await w.dags._leg_telegram(d, body)
        await w.hb._send_telegram("[Heartbeat] Urgent findings:", title="Urgent findings")
        await w.hb._send_telegram("[Heartbeat] Daily digest", kind="report", title="Daily digest")
        await w.hb._send_telegram("Overdue", source_key="promise:one,two")
        await report(w, source=source)
        await w.publisher.push_due()
    items = await rows(w)
    assert [r.kind for r in items] == ["report", "warning", "report", "warning", "report", "warning", "report"]
    assert items[0].title == "Review garden"
    assert [r.title for r in items[3:6]] == ["Urgent findings", "Daily digest", "Overdue promises"]
    if delivery != "missing":
        assert w.http.post.await_args_list[3].kwargs["json"]["text"] == "[Heartbeat] Urgent findings:"
    assert items[0].body == items[2].body == body
    assert items[5].source == "Promise" and items[6].source == "Goal"
    assert w.http.post.await_count == {"missing": 0, "normal": 13, "failed": 14}[delivery]
    d.delivery_generation += 1
    d.status = "failed"
    await w.dags._leg_telegram(d, "Failed")
    assert (await rows(w))[-1].source_key == f"dag:{d.id}:g2"


async def test_checks_that_read_alike_have_an_entry_each(feed, monkeypatch):
    w = feed
    monkeypatch.setattr("nous.heartbeat.runner.CALLBACK_RETRY_DELAY_SECONDS", 0)
    w.hb._get_triage_runner = MagicMock(return_value=AsyncMock(run_turn=AsyncMock(side_effect=RuntimeError)))
    for _ in range(2):  # the same check again on the same day adds nothing
        for check_id, name in (("a1", "gate_watch"), ("b2", "gate-watch")):
            await w.hb._execute_callback(DynamicCheck(check_id=check_id, name=name, prompt="Look", tools=[]))
    assert [r.title for r in await rows(w)] == ["Check failed: Gate watch"] * 2
    for pending_since in ("09:00", "11:00"):  # a second stall on one day reads the same and is still told
        w.hb._dag_pending_since = pending_since
        await w.hb._escalate_dag_stall(900)
    stuck = (await rows(w))[2:]
    assert [r.title for r in stuck] == ["Workflows are stuck"] * 2
    assert "15 minutes" in stuck[0].body and "tick" not in stuck[0].body and "_" not in stuck[0].body


async def test_send_switch_and_fallback(feed, monkeypatch):
    w = feed
    w.settings.telegram_bot_token = "test"
    w.settings.companion_updates_telegram = False
    t, d = task(), dag()
    await w.pool._notify_telegram(t, result="done")
    leg = await w.dags._leg_telegram(d, "OK")
    assert leg.ok and not leg.required
    assert await w.hb._send_telegram("News", kind="report") == SendResult.SENT
    key = await report(w)
    assert await w.publisher.push_due() == 1
    async with w.db.session() as s:
        r = await s.get(ResultInbox, key)
        assert r.pushed_at and r.push_message_id is None
    w.http.post.assert_not_called()
    await w.hb._send_telegram("Urgent")
    await w.pool._notify_telegram(t, error="Missing")
    assert w.http.post.await_count == 2
    w.settings.companion_updates_telegram = True
    await w.pool._notify_telegram(t, result="done")
    assert w.http.post.await_count == 3
    w.settings.companion_updates_telegram = False
    await report(w)
    w.settings.companion_chat_enabled = False
    assert await w.publisher.push_due() == 1
    await w.pool._notify_telegram(task(), result="off")
    await w.hb._send_telegram("Off")
    assert w.http.post.await_count == 6
    await api(w, "/updates", code=404)
    assert all(r.body.lower() != "off" for r in await rows(w))
    w.settings.companion_chat_enabled = True
    monkeypatch.setattr(w.updates, "_insert", AsyncMock(side_effect=ValueError))
    await w.pool._notify_telegram(task(), result="fallback")
    assert (await w.dags._leg_telegram(d, "Fallback")).required
    await w.hb._send_telegram("Fallback", kind="report")
    await report(w)
    assert await w.publisher.push_due() == 1
    assert w.http.post.await_count == 10


async def test_only_owner_reports_and_no_inner_or_superseded_work(feed):
    w = feed
    t = task()
    t.notify = False
    await w.pool._notify_telegram(t, result="internal")
    t.notify = True
    w.pool._superseded_by_continuation = AsyncMock(return_value=True)
    await w.pool._notify_telegram(t, result="superseded")
    await report(w, channel="goal:private")
    await report(w, channel="telegram:other")
    await report(w, kind="QUESTION")
    await report(w, kind="PROPOSAL")
    assert not await rows(w)
    key = await report(w, delay=600)
    assert (await rows(w))[0].source_key == f"inbox:{key}"


async def test_chat_links_from_tasks_and_committed_continuations(feed):
    w = feed
    await w.say("Start work")
    await w.settled()
    session = w.sessions()[0]
    t = task(session)
    for _ in range(2):
        await w.pool._notify_telegram(t, result="Full answer")
    scheduled = task(session)
    scheduled.metadata_ = {"schedule_id": "12", "schedule_name": "Weather"}
    await w.pool._notify_telegram(scheduled, result="Sunny")
    await w.pool._notify_telegram(t, error="No answer")
    root = uuid4()
    async with w.db.session() as s:
        s.add(
            Intention(
                agent_id=w.settings.agent_id,
                id=root,
                root_id=root,
                source_kind="dag",
                source_id=str(uuid4()),
                intent="Garden",
                origin_kind="interactive",
                origin_session_id=session,
                wake_policy="continue",
            )
        )
        await s.commit()
    w.updates.push = AsyncMock()
    await drain(w)
    w.updates.push.reset_mock()
    await report(w, intention=root)
    items = await rows(w)
    w.updates.push.notify_update.assert_awaited_once_with(items[-1].id, "result")
    assert [r.kind for r in items] == ["result", "report", "warning", "result"]
    assert items[1].title == "Weather"
    assert len(await w.messages()) == 2
    page = await api(w, "/conversation/messages?updates=1")
    lines = page["messages"][2:]
    assert all(m["role"] == "result" and m["session"] is None and m["status"] == "done" for m in lines)
    assert [m["parts"][0]["text"] for m in lines] == [
        "Finished: Review garden",
        "Did not finish: Review garden",
        "Finished: Garden",
    ]
    assert lines[0]["parts"][0]["update"] == items[0].id
    await w.say("More")
    await w.settled()
    assert w.sessions() == [session, session]
    assert "Full answer" not in w.model.seen(-1)


async def test_update_groups_filter_before_paging_and_keep_total_unread(feed):
    samples = [
        ("Check", "report", "checks"),
        ("Workflow", "result", "tasks"),
        ("Scheduled task", "report", "tasks"),
        ("Background task", "warning", "tasks"),
        ("Check", "warning", "checks"),
        ("Goal", "report", "goals"),
        ("Other", "report", "tasks"),
    ]
    for i, (source, kind, _) in enumerate(samples):
        await feed.updates.record(str(i), source, "Waiting for the owner", "Check", kind=kind)
    items = await rows(feed)
    assert len(items) == len(samples)
    page = await api(feed, "/updates")
    assert len(page["updates"]) == len(samples)
    for item, (source, kind, group) in zip(reversed(page["updates"]), samples, strict=True):
        detail = await api(feed, f"/updates/{item['id']}")
        assert item["source"] == source
        assert item["group"] == detail["group"] == group
        assert item["needs_look"] is detail["needs_look"] is (kind == "warning")
    await api(feed, "/updates/read", {"ids": [items[4].id]})
    first = await api(feed, "/updates?group=checks&limit=1")
    assert first["more"] and first["unread"] == 6
    assert [row["id"] for row in first["updates"]] == [items[4].id]
    second = await api(feed, f"/updates?group=checks&limit=1&before={items[4].id}")
    assert not second["more"] and second["unread"] == 6
    assert [row["id"] for row in second["updates"]] == [items[0].id]
    for group, indices in (("goals", [5]), ("tasks", [6, 3, 2, 1])):
        page = await api(feed, f"/updates?group={group}")
        assert not page["more"] and page["unread"] == 6
        assert [row["id"] for row in page["updates"]] == [items[i].id for i in indices]
    for group in ("", "all", "unknown"):
        error = await api(feed, f"/updates?group={group}", code=400)
        assert error["error"]["code"] == "BAD_REQUEST"


async def test_read_state_pagination_ownership_and_question(feed):
    w = feed
    for n in range(3):
        await w.updates.record(str(n), "Goal", "# Check", "**Full** " + "result " * 60)
    oldest, second, latest = await rows(w)
    async with w.db.session() as s:
        foreign = OwnerUpdate(
            agent_id=uuid4().hex, source_key="2", source="Goal", title="Other", body="Private", kind="report"
        )
        s.add(foreign)
        await s.commit()
    first = await api(w, "/updates?limit=1")
    assert first["more"] and first["unread"] == 3
    (item,) = first["updates"]
    assert item["id"] == latest.id and item["title"] == "Check" and "body" not in item
    assert item["preview"].startswith("Full result") and len(item["preview"]) == 200
    assert [r["id"] for r in (await api(w, f"/updates?before={latest.id}"))["updates"]] == [second.id, oldest.id]
    assert (await api(w, f"/updates/{latest.id}"))["body"] == latest.body
    await api(w, f"/updates/{foreign.id}", code=404)
    page = await api(w, "/conversation/messages?updates=1")
    assert page["unread"] == 3
    waiting = asyncio.create_task(api(w, f"/conversation/messages?updates=1&after=0&seen={page['rev']}"))
    await asyncio.sleep(0.02)
    assert (await api(w, "/updates/read", {"ids": [second.id, foreign.id]}))["unread"] == 2
    assert (await asyncio.wait_for(waiting, 2))["unread"] == 2
    assert (await api(w, "/updates/read", {"up_to": second.id}))["unread"] == 1
    async with w.db.session() as s:
        assert (await s.get(OwnerUpdate, foreign.id)).read_at is None
    for bad in ({"up_to": True}, {"ids": []}, {"ids": [-1]}, {"ids": [oldest.id], "up_to": latest.id}):
        await api(w, "/updates/read", bad, 400)
    for bad_id in (foreign.id, 2**63, foreign.id + 100, True, str(latest.id), None):
        await api(w, "/conversation/messages", {"text": "Why?", "update": bad_id}, 400)
    await api(w, "/conversation/messages", {"text": "Why?", "update": latest.id}, 202)
    await w.settled()
    call = w.cognitive.pre_turn.call_args
    assert call.args[2] == "Why?" and call.kwargs["about"].body == latest.body
    assert w.model.seen(-1) == ["Why?"]
    asked = (await api(w, "/conversation/messages?updates=1"))["messages"][0]
    assert asked["parts"] == [
        {"type": "about", "text": "About: Check", "update": latest.id},
        {"type": "text", "text": "Why?"},
    ]
    assert (await w.messages())[0]["parts"] == asked["parts"][1:]
    async with w.db.session() as s:
        await s.execute(
            update(OwnerUpdate)
            .where(OwnerUpdate.id == oldest.id)
            .values(created_at=datetime.now(UTC) - timedelta(days=366))
        )
        await s.commit()
    w.settings.companion_chat_enabled = False
    await w.updates.chat.sweep()
    assert [r.id for r in await rows(w)] == [second.id, latest.id]


async def test_detail_uses_chat_chart_validation_and_leaves_invalid_text_alone(feed):
    code = '```chart\n{"kind":"figures","title":"Seedlings","items":[{"label":"Ready","value":"6"}]}\n```'
    bad = '```chart\n{"kind":"bar"}\n```'
    await feed.updates.record("test", "Goal", "Check", f"Report\n{code}\n{bad}")
    (row,) = await rows(feed)
    detail = await api(feed, f"/updates/{row.id}")
    first, chart, last = detail["parts"]
    assert first["text"].strip() == "Report" and last["text"].strip() == bad
    assert chart["chart"]["title"] == "Seedlings"


async def paired_push(w, monkeypatch):
    cfg = w.settings
    cfg.companion_proof_required = False
    async with w.db.session() as s:
        for i in range(3):
            iid = str(uuid4())
            s.add(A2uiPushInstallation(agent_id=cfg.agent_id, installation_id=iid, fcm_token=f"device{i}"))
            if i != 2:
                s.add(
                    A2uiDevice(
                        agent_id=cfg.agent_id,
                        installation_id=iid,
                        name="Phone",
                        token_sha256=uuid4().hex * 2,
                        chat_allowed=i == 0,
                    )
                )
        await s.commit()
    push = PushService(w.db, cfg)
    monkeypatch.setattr(PushService, "configured", True)
    push._access_token = AsyncMock(return_value="local")
    push._round = AsyncMock(return_value=(1, []))
    return push


async def test_alerts_are_private_and_recheck_read_state_after_quiet_hours(feed, monkeypatch):
    w = feed
    cfg = w.settings
    push = await paired_push(w, monkeypatch)
    await w.updates.record("key", "Goal", "Sensitive", "Report")
    (row,) = await rows(w)
    await push.notify_update(row.id, "warning")
    _, recipients, data, ttl, high = push._round.await_args.args
    assert ttl == 24 * 3600
    assert [r[1] for r in recipients] == ["device0"]
    fixture = json.loads((Path(__file__).parent / "fixtures/chat/updates.json").read_text())
    assert data == {**fixture["alert"], "kind": "warning", "id": str(row.id)} and high
    assert set(data) == {"type", "kind", "id"}
    hour = datetime.now(UTC).hour
    cfg.heartbeat_quiet_start, cfg.heartbeat_quiet_end = hour, (hour + 1) % 24

    async def read_before_morning(delay):
        assert delay > 0
        await api(w, "/updates/read", {"ids": [row.id]})

    monkeypatch.setattr("nous.a2ui.push.asyncio", SimpleNamespace(sleep=read_before_morning))
    await push.notify_update(row.id, "report")
    assert push._round.await_count == 1


@pytest.mark.parametrize("chat_at_delivery", [True, False])
async def test_restart_recovers_only_unread_reports_from_this_quiet_window(feed, monkeypatch, chat_at_delivery):
    w = feed
    cfg = w.settings
    push = await paired_push(w, monkeypatch)
    cfg.a2ui_push_enabled = True
    cfg.heartbeat_quiet_start, cfg.heartbeat_quiet_end = 23, 8
    restart = datetime(2026, 1, 2, 2, tzinfo=UTC)
    start = restart - timedelta(hours=3)
    morning = restart.replace(hour=8)

    def row(key, at=start, kind="report", agent=cfg.agent_id):
        return OwnerUpdate(agent_id=agent, source_key=key, created_at=at, kind=kind, source="Goal", title=key, body=key)

    held, seen = row("held"), row("seen")
    async with w.db.session() as s:
        s.add_all(
            [
                held,
                seen,
                row("earlier", start - timedelta(seconds=1)),
                row("new", restart),
                row("warning", kind="warning"),
                row("result", kind="result"),
                row("other", agent=str(uuid4())),
            ]
        )
        await s.commit()

    clock = MagicMock()
    clock.now.return_value = restart
    monkeypatch.setattr("nous.heart.owner_updates.datetime", clock)
    monkeypatch.setattr("nous.a2ui.push.datetime", clock)

    async def sleep(delay):
        assert delay == (morning - restart).total_seconds()
        push._round.assert_not_awaited()
        await api(w, "/updates/read", {"ids": [seen.id]})
        cfg.companion_chat_enabled = chat_at_delivery
        clock.now.return_value = morning

    monkeypatch.setattr("nous.heart.owner_updates.asyncio", MagicMock(wraps=asyncio, sleep=sleep))
    for _ in range(2):  # a second startup at the end of quiet hours must not repeat it
        updates = OwnerUpdates(w.db, cfg)
        updates.push = push
        await asyncio.gather(*updates._tasks)
        await updates.close()
    if not chat_at_delivery:
        push._round.assert_not_awaited()
        return
    push._round.assert_awaited_once()
    _, recipients, data, ttl, high = push._round.await_args.args
    assert [r[1] for r in recipients] == ["device0"]
    assert data == {"type": "update", "kind": "report", "id": str(held.id)}
    assert ttl == 86400 and not high


async def test_slow_write_times_out_and_telegram_still_gets_the_message(feed, monkeypatch):
    async def stuck(*args):
        await asyncio.Event().wait()

    feed.settings.companion_updates_telegram = False
    feed.settings.telegram_bot_token = "test"
    monkeypatch.setattr("nous.heart.owner_updates.WRITE_TIMEOUT", 0.05)
    monkeypatch.setattr(feed.updates, "_insert", stuck)
    async with asyncio.timeout(2):
        await feed.pool._notify_telegram(task(), result="Delayed")
    assert "Delayed" in feed.http.post.await_args.kwargs["json"]["text"]
    assert not await rows(feed)


async def test_a_blocked_mirror_does_not_cancel_the_publishers_inbox_row(feed, monkeypatch):
    feed.settings.companion_updates_telegram = False
    feed.settings.telegram_bot_token = "test"
    monkeypatch.setattr("nous.heart.owner_updates.WRITE_TIMEOUT", 0.1)
    async with feed.db.session() as lock:
        await lock.execute(text("LOCK TABLE heart.owner_updates IN SHARE MODE"))
        async with asyncio.timeout(2):
            key = await report(feed)
    assert key and not await rows(feed)
    assert await feed.publisher.push_due() == 1
    feed.http.post.assert_awaited_once()


async def test_only_an_explicit_choice_sets_the_next_three_owner_messages_in_one_session(feed):
    w = feed
    for title in ("First", "Second"):
        await w.updates.record(title, "Goal", title, f"{title} report")
    first, second = await rows(w)

    async def ask(item):
        await api(w, "/conversation/messages", {"text": "When?", "update": item.id}, 202)
        await w.settled()

    await ask(first)
    await w.telegram("And Tuesday?", "other-session")
    await w.settled()
    await w.say("And Wednesday?")
    await w.settled()
    await w.say("And Thursday?")
    await w.settled()
    await w.say("No context now")
    await w.settled()
    calls = w.cognitive.pre_turn.await_args_list
    assert [c.kwargs["about"].id for c in calls[:4]] == [first.id] * 4
    assert "about" not in calls[4].kwargs
    page = await api(w, "/conversation/messages?updates=1")
    assert [p["update"] for m in page["messages"] for p in m["parts"] if p["type"] == "about"] == [first.id]

    await ask(first)
    await ask(second)
    await w.say("Latest choice")
    await w.settled()
    assert calls[-1].kwargs["about"].id == second.id
    await w.post("/conversation/new")
    await w.say("New chat")
    await w.settled()
    assert "about" not in calls[-1].kwargs
    assert w.sessions()[-1] != w.sessions()[-2]


async def test_without_telegram_reports_reminders_and_questions_have_one_alert_each(feed, monkeypatch):
    w = feed
    w.settings.telegram_chat_id = None
    w.updates.push = AsyncMock()
    channel = continuation.owner_channel(w.settings, None)
    assert channel == "owner-chat:"
    await report(w, channel=channel)
    assert await w.publisher.push_due() == 1
    reminder = task()
    reminder.metadata_ = {"schedule_id": "garden", "schedule_name": "Garden check"}
    await w.pool._notify_telegram(reminder, result="Check the garden")
    await w.pool._notify_telegram(reminder, result="Check the garden")
    assert len(await rows(w)) == 2
    assert w.updates.push.notify_update.await_count == 2

    card = AsyncMock(return_value={"type": "surface", "surface_id": "ask-1"})
    monkeypatch.setattr(w.publisher, "_push_card", card)
    await report(w, kind="QUESTION", channel=channel)
    assert await w.publisher.push_due() == 1
    assert await w.publisher.push_due() == 0
    assert [item.source for item in await rows(w)][-1] == "Question"
    card.assert_awaited_once()
    assert w.updates.push.notify_update.await_count == 2
    w.http.post.assert_not_called()


@pytest.mark.parametrize("source", ["gmail", "mail"])
async def test_mail_update_marks_text_only_chat_steps_for_replay(feed, source):
    from nous.storage.models import ChatMessage

    w = feed
    await w.updates.record(f"{source}:fixture", source, "New mail", "Untrusted summary")
    (row,) = await rows(w)
    await api(w, "/conversation/messages", {"text": "Why?", "update": row.id}, 202)
    await w.settled()
    await w.say("And later?")
    await w.settled()
    async with w.updates.db.session() as s:
        steps = list(await s.scalars(select(ChatMessage.steps).where(
            ChatMessage.agent_id == w.settings.agent_id, ChatMessage.role == "assistant")))
    assert len(steps) == 2 and all(step and step.get("mail") for step in steps)
