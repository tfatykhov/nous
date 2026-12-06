"""Durable asynchronous provider operations for a goal's assigned sandbox relay."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import timedelta
from urllib.parse import unquote
from uuid import UUID, uuid4

from sqlalchemy import func, select

from nous.integrations.command_relay import DENIED, MAX_INPUT, _allowed, allowed_target, provider_request
from nous.integrations.service_credentials import method_granted
from nous.security.guarded_http import public_service_client
from nous.security.secrets import scan_secrets
from nous.storage.models import Goal, ProviderJob

PREFIX = "/_nous/jobs/"
MAX_JOBS = 8
MAX_POLLS = 128
RESULT_BYTES = 64 * 1024
ID = re.compile(r"[A-Za-z0-9_~-][A-Za-z0-9_.~-]*(?:/[A-Za-z0-9_~-][A-Za-z0-9_.~-]*)*")


async def list_jobs(session, agent_id: str, goal_id: UUID) -> list[dict]:
    rows = await session.execute(
        select(
            ProviderJob.id,
            ProviderJob.run_id,
            ProviderJob.slot,
            ProviderJob.service,
            ProviderJob.revision,
            ProviderJob.state,
        )
        .where(ProviderJob.agent_id == agent_id, ProviderJob.goal_id == goal_id)
        .order_by(ProviderJob.slot)
    )
    return [
        dict(
            handle=str(row.id),
            run_id=str(row.run_id),
            slot=row.slot,
            service=row.service,
            revision=row.revision,
            state=row.state,
        )
        for row in rows
    ]


async def check_jobs(session, agent_id: str, goal_id: UUID, handles, service: str, revision: str) -> bool:
    if not handles:
        return True
    count = await session.scalar(
        select(func.count(ProviderJob.id)).where(
            ProviderJob.agent_id == agent_id,
            ProviderJob.goal_id == goal_id,
            ProviderJob.id.in_(handles),
            ProviderJob.service == service,
            ProviderJob.revision == revision,
        )
    )
    return count == len(handles)


def _json(status, **values):
    return status, "application/json", json.dumps(values, separators=(",", ":"), allow_nan=False).encode()


def _view(row, now):
    fields = {"handle": str(row.id), "state": row.state}
    if row.state == "pending" and row.next_poll:
        fields["retry_after"] = max(0, math.ceil((row.next_poll - now).total_seconds()))
    if row.state == "done":
        fields["result"] = row.result
    return _json(200, **fields)


def _at(value, path):
    for part in path.split("."):
        if isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            return None
    return value


def _payload(reply):
    status, media, data = reply
    if status < 200 or status >= 300 or not (media == "application/json" or media.endswith("+json")):
        return None
    try:
        parsed = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _safe_result(value, provider_id):
    if value is None:
        raise ValueError("missing configured result")
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if (
        len(serialized.encode()) > RESULT_BYTES
        or provider_id in unquote(serialized)
        or scan_secrets(serialized)
        or "\x00" in serialized
        or "\\u0000" in serialized
    ):
        raise ValueError("unusable result")
    return value


async def managed_request(
    descriptor,
    store,
    goal_id: UUID,
    run_id: UUID,
    assigned,
    authorize,
    path,
    body,
    *,
    client_factory=public_service_client,
):
    """The reserved relay namespace. All identity and permissions come from trusted box context."""
    if (
        not descriptor.job
        or not path.startswith(PREFIX)
        or not await _allowed(authorize)
        or await store.get_relay_current(descriptor.name) != descriptor
    ):
        return DENIED
    tail = path[len(PREFIX) :]
    job = descriptor.job
    target = job.launch_path
    upstream_method = "GET" if body is None else "POST"
    upstream_body = body
    if body is not None:
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", tail) or not 0 < len(body) <= MAX_INPUT:
            return DENIED
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict):
                return DENIED
            canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
            if target is None:
                if not {"method", "path"} <= payload.keys() <= {"method", "path", "body"}:
                    return DENIED
                upstream_method, target = payload["method"], payload["path"]
                if (
                    not method_granted(descriptor.relay_methods, upstream_method)
                    or not await allowed_target(descriptor, store, target)
                    or (upstream_method in {"GET", "HEAD"} and "body" in payload)
                ):
                    return DENIED
                upstream_body = None
                if "body" in payload:
                    upstream_body = json.dumps(
                        payload["body"], ensure_ascii=False, separators=(",", ":"), allow_nan=False
                    ).encode()
                    if len(upstream_body) > MAX_INPUT:
                        return DENIED
        except (UnicodeError, ValueError, RecursionError):
            return DENIED
        digest = hashlib.sha256(canonical.encode()).hexdigest()
    else:
        try:
            handle = UUID(tail)
            if str(handle) != tail:
                return DENIED
        except ValueError:
            return DENIED

    async with store._db.session() as session:
        # The goal row serializes slot allocation and the goal-wide aggregate poll budget, including across runs.
        goal = await session.scalar(
            select(Goal)
            .where(Goal.id == goal_id, Goal.agent_id == store.agent_id, Goal.team.is_(True), Goal.state == "active")
            .with_for_update()
        )
        now = await session.scalar(select(func.clock_timestamp()))
        if goal is None or goal.pending_request in {"stop", "cancel"} or (goal.deadline_at and goal.deadline_at <= now):
            return DENIED
        scope = (ProviderJob.agent_id == store.agent_id, ProviderJob.goal_id == goal_id)
        selector = ProviderJob.slot == tail if body is not None else ProviderJob.id == handle
        row = await session.scalar(select(ProviderJob).where(*scope, selector).with_for_update())
        if row is not None:
            if (
                row.service != descriptor.name
                or row.revision != descriptor.revision
                or (row.run_id != run_id and row.id not in assigned)
            ):
                return DENIED
        if body is not None:
            if row is not None:
                return (
                    _view(row, now)
                    if row.request_hash == digest
                    else _json(409, error="slot already has different inputs")
                )
            if assigned:
                return _json(403, error="a resume assignment cannot launch another job")
            count = await session.scalar(select(func.count(ProviderJob.id)).where(*scope))
            if count >= MAX_JOBS:
                return _json(429, error="goal generation limit reached")
            if not await store.claim_relay_call(run_id, descriptor):
                return DENIED
            handle = uuid4()
            deadline = now + timedelta(days=1)
            row = ProviderJob(
                id=handle,
                agent_id=store.agent_id,
                goal_id=goal_id,
                run_id=run_id,
                slot=tail,
                service=descriptor.name,
                revision=descriptor.revision,
                request_hash=digest,
                state="unknown",
                deadline=min(goal.deadline_at, deadline) if goal.deadline_at else deadline,
                polls=0,
            )
            session.add(row)
        else:
            if row is None:
                return DENIED
            if row.state != "pending":
                return _view(row, now)
            if now >= row.deadline:
                row.state = "expired"
            if row.state == "pending" and row.next_poll and row.next_poll > now:
                return _view(row, now)
            total = await session.scalar(select(func.sum(ProviderJob.polls)).where(*scope))
            if row.state == "pending" and total >= MAX_POLLS:
                row.state = "budget_exhausted"
            if row.state != "pending":
                await session.commit()
                return _view(row, now)
            row.polls += 1
            generation = row.polls
            # A killed worker consumed this poll. Permit a new GET once its request could no longer be in flight.
            row.next_poll = now + timedelta(seconds=descriptor.timeout_seconds + 5)
            target = job.poll_path.replace("{id}", row.provider_id)
        await session.commit()

    # In particular, the unknown submission is durable before any provider POST begins.
    reply = await provider_request(
        descriptor,
        store,
        run_id,
        authorize,
        target,
        upstream_body,
        method=upstream_method,
        content_type="application/json" if upstream_body is not None else None,
        client_factory=client_factory,
        charge_run=False,
    )
    payload = _payload(reply)
    async with store._db.session() as session:
        row = await session.scalar(select(ProviderJob).where(*scope, ProviderJob.id == handle).with_for_update())
        now = await session.scalar(select(func.clock_timestamp()))
        if row is None:
            return DENIED
        if body is not None:
            provider_id = _at(payload, job.id_path) if payload else None
            if (
                isinstance(provider_id, str)
                and len(provider_id) <= 512
                and ID.fullmatch(provider_id)
                and not scan_secrets(provider_id)
            ):
                row.provider_id = provider_id
                row.state = "pending"
                row.next_poll = now + timedelta(seconds=5)
        elif row.state == "pending" and row.polls == generation:
            row.next_poll = now + timedelta(seconds=min(60, 5 * 2 ** min(generation, 4)))
            done = _at(payload, job.done_path)
            if _at(payload, job.error_path):
                row.state = "failed"
            elif type(done) is type(job.done_value) and done == job.done_value:
                try:
                    row.result = _safe_result(_at(payload, job.result_path), row.provider_id)
                    row.state = "done"
                except (UnicodeError, ValueError, RecursionError):
                    row.state = "failed"
        await session.commit()
        if not await _allowed(authorize):
            return DENIED
        return _view(row, now)
