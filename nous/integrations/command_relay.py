"""Forward one request from an assigned command to an exact owner-approved provider endpoint."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit
from uuid import UUID

from nous.integrations.service_credentials import ServiceCredentialStore, ServiceDescriptor
from nous.integrations.service_request import ClientFactory
from nous.security.guarded_http import public_service_client

Reply = tuple[int, str, bytes]
DENIED: Reply = (403, "application/json", b'{"error":"relay access denied"}')
UNAVAILABLE: Reply = (502, "application/json", b'{"error":"provider unavailable"}')
MAX_INPUT = 1024 * 1024
MAX_OUTPUT = 10 * 1024 * 1024


async def _allowed(authorize: Callable[[], Awaitable[None]]) -> bool:
    try:
        await authorize()
    except Exception:
        return False
    return True


async def forward_request(
    descriptor: ServiceDescriptor,
    store: ServiceCredentialStore,
    run_id: UUID,
    authorize: Callable[[], Awaitable[None]],
    path: str,
    body: bytes,
    *,
    client_factory: ClientFactory = public_service_client,
) -> Reply:
    if path not in descriptor.relay_paths or not 0 < len(body) <= MAX_INPUT:
        return DENIED
    try:
        if not isinstance(json.loads(body), dict):
            return DENIED
    except (ValueError, RecursionError):
        return DENIED

    origin = urlsplit(descriptor.url)
    base = f"{origin.scheme}://{origin.netloc}"
    limit = min(MAX_OUTPUT, descriptor.max_bytes)
    try:
        async with asyncio.timeout(descriptor.timeout_seconds):
            async with client_factory(base, limit, descriptor.timeout_seconds) as client:
                if not await _allowed(authorize) or not await store.claim_relay_call(run_id, descriptor):
                    return DENIED
                key = await store.open_key(descriptor)
                if not await _allowed(authorize):
                    return DENIED
                response = await client.post(
                    base + path,
                    content=body,
                    headers={"Content-Type": "application/json", descriptor.auth_header: key},
                    follow_redirects=False,
                )
                if not response.is_success:
                    return UNAVAILABLE
                media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                data = response.content
                if media not in {"application/json", "text/event-stream"} or len(data) > limit:
                    return UNAVAILABLE
                if any(value.encode() in data for value in {key, key.split()[-1]}):
                    return UNAVAILABLE
                if not await _allowed(authorize):
                    return DENIED
                return response.status_code, media, data
    except Exception:
        # Exceptions can include provider headers or request content.
        return UNAVAILABLE
