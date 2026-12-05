"""A Telegram acknowledgement is evidence only for the bytes, destination and goal that obtained it."""

import asyncio
import hashlib
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from f099_support import CHAN
from sqlalchemy import select

from nous.api.call_outcome import CallOutcome, TelegramDelivery, _current
from nous.api.telegram_tools import create_send_file_tool
from nous.api import telegram_delivery
from nous.goals.store import GoalStore
from nous.storage.models import TelegramDelivery as Receipt

pytestmark = pytest.mark.postgres_only
DATA = b"immutable document\x00\xff"
ACK = {"ok": True, "result": {"chat": {"id": -123}, "message_id": 51}}


@pytest.fixture
async def binding(db, settings, tmp_path):
    agent = "test-delivery-" + uuid.uuid4().hex
    goal = await GoalStore(db, agent, settings).create(
        title="One output",
        objective="Deliver one document",
        done_when="Telegram accepts the document",
        proposed_by="owner",
        origin_channel=CHAN,
    )
    file = tmp_path / "delivered.pdf"
    file.write_bytes(DATA)

    async def copy(limit, sink):
        data = file.read_bytes()
        assert limit >= len(data)
        sink.write(data)
        return hashlib.sha256(data).hexdigest()

    return TelegramDelivery(
        agent,
        goal.id,
        "s1",
        "tasks/1/out/delivered.pdf",
        uuid.uuid4(),
        str(file),
        "-123",
        hashlib.sha256(DATA).hexdigest(),
        db,
        copy,
        AsyncMock(),
    )


def provider(status=200, payload=ACK):
    return SimpleNamespace(post=AsyncMock(return_value=httpx.Response(status, json=payload)))


async def send(binding, client, *, cleanup=False):
    outcome = CallOutcome(telegram_delivery=binding)
    handler = create_send_file_tool(
        SimpleNamespace(telegram_bot_token="fixture-token", telegram_chat_id="-123"), client
    )
    marker = _current.set(outcome)
    try:
        result = await handler(file_path=binding.file_path, step_id=binding.step_id, cleanup=cleanup)
    finally:
        _current.reset(marker)
    return result, outcome


async def saved(binding):
    async with binding.db.session() as s:
        return (await s.execute(select(Receipt).where(Receipt.goal_id == binding.goal_id))).scalar_one_or_none()


async def test_concurrent_upload_then_cross_session_replay(binding):
    started, release = asyncio.Event(), asyncio.Event()

    async def upload(url, *, files, data, follow_redirects):
        assert follow_redirects is False
        assert files["document"][1].read() == DATA and data["chat_id"] == "-123"
        assert (await saved(binding)).state == "unknown"
        started.set()
        await release.wait()
        return httpx.Response(200, json=ACK)

    client = SimpleNamespace(post=AsyncMock(side_effect=upload))
    first = asyncio.create_task(send(binding, client))
    try:
        await asyncio.wait_for(started.wait(), 8)
        concurrent = await asyncio.gather(*(send(binding, client) for _ in range(3)))
        assert all(r["is_error"] and o.uncertain for r, o in concurrent)
    finally:
        release.set()
        result, outcome = await first
    assert not result.get("is_error") and outcome.external_ref == "51"
    row = await saved(binding)
    assert (row.state, row.message_id, row.chat_id, row.sha256, row.step_id, row.producer_root_id) == (
        "sent",
        51,
        "-123",
        binding.sha256,
        "s1",
        binding.producer_root_id,
    )
    assert row.sent_at and row.created_at and row.updated_at
    replay, outcome = await send(replace(binding, replay_only=True), client)
    assert "Already delivered" in replay["content"][0]["text"] and outcome.external_ref == "51"
    assert (await send(replace(binding, producer_root_id=uuid.uuid4()), client))[0]["is_error"]
    assert client.post.await_count == 1


async def test_unknown_after_receipt_write_failure_cannot_resend(binding, monkeypatch):
    client = provider()
    monkeypatch.setattr(telegram_delivery, "finish", AsyncMock(side_effect=RuntimeError("database offline")))
    assert (await send(binding, client))[1].uncertain
    assert (await saved(binding)).state == "unknown"
    assert (await send(binding, client))[1].uncertain and client.post.await_count == 1


async def test_process_stops_after_transport_and_next_run_observes_unknown(binding):
    reached = asyncio.Event()

    async def upload(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    client = SimpleNamespace(post=AsyncMock(side_effect=upload))
    active = asyncio.create_task(send(binding, client))
    try:
        await asyncio.wait_for(reached.wait(), 8)
    finally:
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
    assert (await saved(binding)).state == "unknown"
    restarted, outcome = await send(binding, client)
    assert restarted["is_error"] and outcome.uncertain
    assert client.post.await_count == 1


async def test_definite_connection_failure_can_retry_and_changed_authorization_cannot_send(binding):
    binding.authorize.side_effect = [None, PermissionError("revoked")]
    client = provider()
    result, _ = await send(binding, client)
    assert result["is_error"] and (await saved(binding)).state == "refused"
    client.post.assert_not_awaited()
    binding.authorize.side_effect = None
    client.post.side_effect = httpx.ConnectError("fixture")
    assert not (await send(binding, client))[1].uncertain
    client.post.side_effect = None
    assert (await send(binding, client))[1].external_ref == "51"


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": True},
        {"ok": True, "result": {"message_id": True, "chat": {"id": -123}}},
        {"ok": True, "result": {"message_id": 51, "chat": {"id": -124}}},
        {"ok": True, "result": {"message_id": 51, "chat": {"id": "-123"}}},
    ],
)
async def test_invalid_provider_evidence_stays_unknown(binding, payload):
    client = provider(payload=payload)
    result, outcome = await send(binding, client)
    assert result["is_error"] and outcome.uncertain and outcome.external_ref is None
    assert (await saved(binding)).message_id is None
    await send(binding, client)
    client.post.assert_awaited_once()


async def test_definite_refusal_retries_only_same_approved_artifact(binding):
    client = provider(429, {"ok": False, "error_code": 429})
    assert not (await send(binding, client))[1].uncertain
    assert (await saved(binding)).state == "refused"
    assert (await send(replace(binding, path="tasks/2/out/other.pdf"), client))[0]["is_error"]
    client.post.return_value = httpx.Response(200, json=ACK)
    assert (await send(binding, client))[1].external_ref == "51"
    assert client.post.await_count == 2


async def test_closed_or_changed_artifact_and_cleanup_cannot_make_a_first_send(binding):
    client = provider()
    for attempt, cleanup in [
        (replace(binding, replay_only=True), False),
        (binding, True),
        (replace(binding, sha256="0" * 64), False),
    ]:
        assert (await send(attempt, client, cleanup=cleanup))[0]["is_error"]
    assert await saved(binding) is None
    assert Path(binding.file_path).read_bytes() == DATA
    client.post.assert_not_awaited()


async def test_model_step_id_without_trusted_context_refuses_before_transport(binding):
    client = provider()
    handler = create_send_file_tool(
        SimpleNamespace(telegram_bot_token="fixture-token", telegram_chat_id="-123"), client
    )
    assert (await handler(file_path=binding.file_path, step_id=binding.step_id))["is_error"]
    client.post.assert_not_awaited()
    assert await saved(binding) is None
