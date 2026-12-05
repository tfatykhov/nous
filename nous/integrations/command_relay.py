"""Forward one request from an assigned command to an exact owner-approved provider endpoint."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import UUID

from nous.box.protocol import relay_get_path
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
    body: bytes | None,
    *,
    client_factory: ClientFactory = public_service_client,
) -> Reply:
    job = getattr(descriptor, "job", None)
    route = unquote(path.partition("?")[0])
    if route.startswith("/_nous/") or (job and body is not None and route == job.launch_path):
        return DENIED
    if job and body is None:
        prefix, suffix = job.poll_path.split("{id}")
        if route.startswith(prefix) and route.endswith(suffix):
            identifier = route[len(prefix) : len(route) - len(suffix)]
            if re.fullmatch(r"[A-Za-z0-9._~/-]+", identifier) and await store.owns_provider_id(
                descriptor.name, identifier
            ):
                return DENIED
    if body is None:
        if not descriptor.relay_allow_get or not relay_get_path(path):
            return DENIED
        reserved = {"key", "api_key", "apikey", "access_token", "authorization", descriptor.auth_header.lower()}
        if any(name.lower() in reserved for name, _ in parse_qsl(urlsplit(path).query, keep_blank_values=True)):
            return DENIED
    else:
        if path not in descriptor.relay_paths or not 0 < len(body) <= MAX_INPUT:
            return DENIED
        try:
            if not isinstance(json.loads(body), dict):
                return DENIED
        except (ValueError, RecursionError):
            return DENIED

    return await provider_request(
        descriptor, store, run_id, authorize, path, body, client_factory=client_factory, charge_run=True
    )


async def provider_request(descriptor, store, run_id, authorize, path, body, *, client_factory, charge_run) -> Reply:
    """Send one already validated same-origin request. Managed operations reserve their own budgets first."""
    origin = urlsplit(descriptor.url)
    base = f"{origin.scheme}://{origin.netloc}"
    limit = min(MAX_OUTPUT, descriptor.max_bytes)
    try:
        async with asyncio.timeout(descriptor.timeout_seconds):
            async with client_factory(base, limit, descriptor.timeout_seconds) as client:
                if not await _allowed(authorize) or (
                    charge_run and not await store.claim_relay_call(run_id, descriptor)
                ):
                    return DENIED
                key = await store.open_key(descriptor)
                if not await _allowed(authorize):
                    return DENIED
                headers = {descriptor.auth_header: key}
                if body is None:
                    response = await client.get(base + path, headers=headers, follow_redirects=False)
                else:
                    headers["Content-Type"] = "application/json"
                    response = await client.post(base + path, content=body, headers=headers, follow_redirects=False)
                if not response.is_success:
                    return UNAVAILABLE
                media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                data = response.content
                if len(data) > limit or (body is not None and media not in {"application/json", "text/event-stream"}):
                    return UNAVAILABLE
                if not re.fullmatch(r"[A-Za-z0-9.+-]{1,64}/[A-Za-z0-9.+-]{1,64}", media):
                    media = "application/octet-stream"
                if any(value.encode() in data for value in {key, key.split()[-1]}):
                    return UNAVAILABLE
                if not charge_run and media == "application/json":
                    # JSON escapes can conceal a key in the wire bytes and reveal it in a stored result.
                    decoded = unquote(json.dumps(response.json(), ensure_ascii=False))
                    if any(value in decoded or json.dumps(value)[1:-1] in decoded for value in {key, key.split()[-1]}):
                        return UNAVAILABLE
                if not await _allowed(authorize):
                    return DENIED
                return response.status_code, media, data
    except Exception:
        # Exceptions can include provider headers or request content.
        return UNAVAILABLE
