"""The deployment controls belong to the process, never to an owner command."""

import asyncio
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_entry_gate_routes import _rest_app, _send

from nous.api.tools import ToolDispatcher
from nous.config import MEMBER_POLICY, Settings
from nous.heart.schedules import ScheduleManager
from nous.storage.models import Agent
from nous.telegram_bot import NousTelegramBot


def test_empty_list_preserves_registration_and_aliases(monkeypatch):
    monkeypatch.setenv("NOUS_TOOL_ALLOWLIST", "")
    settings = Settings(_env_file=None)
    assert not settings.member_mode and not settings.tool_allowlist
    dispatcher = ToolDispatcher(allowlist=settings.tool_allowlist)
    dispatcher.register("example", AsyncMock(), {})
    dispatcher.register_alias("old", "example", dict, "")
    assert dispatcher.alias_for("old").target == "example"
    assert dispatcher.is_registered("example")
    assert dispatcher.filter_extras({"other": 1}) == {"other": 1}


def test_policy_is_separate_from_member_mode(monkeypatch, caplog):
    monkeypatch.setenv("NOUS_TOOL_ALLOWLIST", " recall_deep, mcp__home__lamp ")
    settings = Settings(_env_file=None, heartbeat_enabled=True)
    assert settings.heartbeat_enabled
    dispatcher = ToolDispatcher(allowlist=settings.tool_allowlist)
    dispatcher.register("recall_deep", AsyncMock(), {})
    dispatcher.register_alias("old", "recall_deep", dict, "")
    assert not dispatcher.alias_for("old")
    dispatcher.validate_allowlist()
    assert "mcp__home__lamp" in caplog.text
    dispatcher.register("mcp__home__lamp", AsyncMock(), {})
    dispatcher.register("mcp__home__other", AsyncMock(), {})
    assert dispatcher.is_registered("mcp__home__lamp")
    assert not dispatcher.is_registered("mcp__home__other")
    with pytest.raises(ValueError, match="typo"):
        ToolDispatcher(allowlist=frozenset({"typo"})).validate_allowlist()
    with pytest.raises(ValueError, match="nonempty"):
        Settings(_env_file=None, member_mode=True, tool_allowlist="")
    with pytest.raises(ValueError, match="owner"):
        Settings(_env_file=None, member_mode=True, owner_route_secret_sha256="a" * 64)


def test_allowlisted_chat_tools_only_exist_on_turns_that_supply_them():
    dispatcher = ToolDispatcher(allowlist=frozenset({"ask_with_card", "show_chart"}))
    dispatcher.validate_allowlist()
    assert not dispatcher.is_registered("show_chart")
    extras = {name: ({"name": name}, object()) for name in ("show_chart", "show_web_media", "bash")}
    extras["ask_with_card"] = ({"name": "bash"}, object())
    assert set(dispatcher.filter_extras(extras)) == {"show_chart"}


async def test_private_text_only():
    sender = uuid4().int % (2**48) + 1
    proof = secrets.token_hex(32)
    with pytest.raises(ValueError, match="exactly one"):
        NousTelegramBot("", member_chat_secret=proof, owner_chat_id=sender)
    bot = NousTelegramBot("", allowed_users={sender}, owner_chat_id=sender, member_chat_secret=proof)
    bot._send = AsyncMock()
    bot._chat_streaming = AsyncMock()
    bot._handle_callback = AsyncMock()
    message = {"chat": {"id": sender, "type": "private"}, "from": {"id": sender}, "text": "Hi"}
    try:
        await bot._handle_update({"callback_query": {"message": message}})
        bot._handle_callback.assert_not_awaited()
        for patch in (
            {"from": {"id": sender + 1}},
            {"chat": {"id": sender, "type": "group"}},
            {"chat": {"id": sender + 1, "type": "private"}},
            {"from": {}},
            {"text": "/approve"},
            {"text": "/identity"},
            {"text": "/done"},
        ):
            await bot._handle_update({"message": {**message, **patch}})
        bot._send.assert_not_awaited()
        for kind in ("photo", "document"):
            await bot._handle_update({"message": {**message, "text": "", kind: [{}], "caption": "ignore"}})
        assert bot._send.await_count == 2
        bot._chat_streaming.assert_not_awaited()
        await bot._handle_update({"message": {**message, "forward_origin": {"type": "hidden_user"}}})
        bot._chat_streaming.assert_awaited_once()
        assert not bot._is_owner(sender, sender)
        assert bot._chat_headers() == {"headers": {"X-Nous-Member-Chat": proof}}
    finally:
        await bot._http.aclose()


async def test_chat_proof_only_opens_text_routes(tmp_path):
    proof = secrets.token_hex(32)
    app = _rest_app(
        tmp_path,
        member_mode=True,
        tool_allowlist="learn_fact",
        owner_route_secret_sha256="",
        mcp_client_ui_secret_sha256="",
        member_chat_secret_sha256=hashlib.sha256(proof.encode()).hexdigest(),
    )
    assert {r.path for r in app.routes} == {"/health", "/chat", "/chat/stream", "/chat/{session_id}"}
    for method, path in [("POST", "/chat"), ("POST", "/chat/stream"), ("DELETE", "/chat/test")]:
        for headers in ({}, {"X-Nous-Owner-Secret": proof}, {"X-Nous-Member-Chat": "wrong"}):
            assert (await _send(app, method, path, headers=headers)).status_code == 403
        response = await _send(app, method, path, headers={"X-Nous-Member-Chat": proof}, json={"message": "Hi"})
        assert response.status_code == 200


@pytest.mark.postgres_only
async def test_schedule_limits_under_lock(db):
    agent = str(uuid4())
    async with db.session() as session:
        session.add(Agent(id=agent, name="test"))
        await session.commit()
    schedules = ScheduleManager(db, agent, member_mode=True)
    now = datetime.now(UTC)
    for values in ({"interval_seconds": 3599}, {"cron_expr": "0,45 * * * *"}):
        with pytest.raises(ValueError, match="one hour"):
            await schedules.create("short", "recurring", **values)
    hourly = await schedules.create(
        "hourly", "recurring", cron_expr="0 * * * *", catch_up_policy="enqueue_missed_with_cap"
    )
    assert hourly.notify and hourly.catch_up_policy == "skip_missed"
    from nous.handlers.subtask_worker import SubtaskWorkerPool

    http = AsyncMock()
    chat = str(uuid4().int % (2**48) + 1)
    settings = Settings(
        _env_file=None,
        member_mode=True,
        tool_allowlist="schedule_task",
        telegram_chat_id=chat,
        telegram_bot_token=secrets.token_hex(16),
    )
    pool = SubtaskWorkerPool(None, None, settings, http_client=http)
    run = SimpleNamespace(id=uuid4(), task=hourly.task, notify=hourly.notify)
    await pool._notify_telegram(run, result="Reminder")
    assert http.post.await_args.kwargs["json"]["chat_id"] == chat
    await schedules.advance(hourly.id, now)
    assert (await schedules.get(hourly.id)).next_fire_at == now + timedelta(hours=1)
    await schedules.create("interval", "recurring", interval_seconds=3600)

    async def once(minutes):
        return await schedules.create("reminder", "once", fire_at=now + timedelta(minutes=minutes))

    for i in range(1, 8):
        await once(i * 10)
    results = await asyncio.gather(once(80), once(90), return_exceptions=True)
    assert sum(isinstance(r, ValueError) and "10 active" in str(r) for r in results) == 1
    assert len(await schedules.list()) == 10
    before = {c.name: getattr(hourly, c.key) for c in hourly.__table__.columns if c.key != "metadata"}
    await schedules.deactivate(hourly.id)
    await once(100)
    with pytest.raises(ValueError, match="10 active"):
        await schedules.restore_row(hourly.id, before, on_current=AsyncMock())
    with pytest.raises(ValueError, match="one hour"):
        await schedules.restore_row(hourly.id, {**before, "cron_expr": "* * * * *"}, on_current=AsyncMock())


def test_member_policy_wins_over_the_environment(monkeypatch):
    fields = set(Settings.model_fields)
    assert set(MEMBER_POLICY) <= fields
    for name in ("GOALS_ENABLED", "COMPANION_CHAT_ENABLED", "HEARTBEAT_ENABLED", "MCP_ENABLED"):
        monkeypatch.setenv(f"NOUS_{name}", "true")
    monkeypatch.setenv("NOUS_EPISODE_SUMMARY_ENABLED", "false")
    monkeypatch.setenv("NOUS_TOOL_ALLOWLIST", "learn_fact")
    for value in ("true", "T", "1", "yes", "Y", "on"):  # every spelling that switches the mode on
        monkeypatch.setenv("NOUS_MEMBER_MODE", value)
        settings = Settings(_env_file=None)
        assert settings.member_mode
        assert {name: getattr(settings, name) for name in MEMBER_POLICY} == MEMBER_POLICY
    monkeypatch.setenv("NOUS_MEMBER_MODE", "false")
    assert Settings(_env_file=None).companion_chat_enabled
