"""Forward one request from an assigned command to an exact owner-approved provider endpoint."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import UUID

from nous.box.protocol import relay_content_type, relay_get_path
from nous.integrations.service_credentials import ServiceCredentialStore, ServiceDescriptor, method_granted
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


async def allowed_target(descriptor, store, path: str) -> bool:
    if not relay_get_path(path):
        return False
    route = unquote(path.partition("?")[0])
    if route == "/_nous" or route.startswith("/_nous/"):
        return False
    reserved = {
        "key",
        "api_key",
        "apikey",
        "access_token",
        "authorization",
        descriptor.auth_header.lower(),
        "_method",
        "x-http-method-override",
    }
    if any(name.lower() in reserved for name, _ in parse_qsl(urlsplit(path).query, keep_blank_values=True)):
        return False
    job = getattr(descriptor, "job", None)
    if job:
        prefix, suffix = job.poll_path.split("{id}")
        if route.startswith(prefix) and route.endswith(suffix):
            identifier = route[len(prefix) : len(route) - len(suffix)]
            if re.fullmatch(r"[A-Za-z0-9._~/-]+", identifier) and await store.owns_provider_id(
                descriptor.name, identifier
            ):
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
    method: str | None = None,
    content_type: str | None = None,
    client_factory: ClientFactory = public_service_client,
) -> Reply:
    method = method if method is not None else ("GET" if body is None else "POST")
    methods = getattr(descriptor, "relay_methods", [])
    if not relay_content_type(content_type) or (body is not None and len(body) > MAX_INPUT):
        return DENIED
    if method in {"GET", "HEAD"} and body:
        return DENIED
    if methods:
        if not method_granted(methods, method):
            return DENIED
    elif method == "GET":
        if not descriptor.relay_allow_get:
            return DENIED
    elif method == "POST":
        if path not in descriptor.relay_paths or not body:
            return DENIED
        try:
            if not isinstance(json.loads(body), dict):
                return DENIED
        except (ValueError, RecursionError):
            return DENIED
        content_type = "application/json"
    else:
        return DENIED
    if not await allowed_target(descriptor, store, path):
        return DENIED
    job = getattr(descriptor, "job", None)
    if job and method == "POST" and unquote(path.partition("?")[0]) == job.launch_path:
        return DENIED

    return await provider_request(
        descriptor,
        store,
        run_id,
        authorize,
        path,
        body,
        method=method,
        content_type=content_type,
        client_factory=client_factory,
        charge_run=True,
    )


async def provider_request(
    descriptor, store, run_id, authorize, path, body, *, method, content_type, client_factory, charge_run
) -> Reply:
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
                if content_type:
                    headers["Content-Type"] = content_type
                response = await client.request(
                    method, base + path, headers=headers, content=body, follow_redirects=False
                )
                # A provider's own refusal (4xx) reaches the command, so it can see what to change in its request.
                if not (response.is_success or response.is_client_error):
                    return UNAVAILABLE
                media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                data = response.content
                generic = bool(getattr(descriptor, "relay_methods", []))
                if len(data) > limit or (
                    not generic and body is not None and media not in {"application/json", "text/event-stream"}
                ):
                    return UNAVAILABLE
                if not re.fullmatch(r"[A-Za-z0-9.+-]{1,64}/[A-Za-z0-9.+-]{1,64}", media):
                    media = "application/octet-stream"
                if any(value.encode() in data for value in {key, key.split()[-1]}):
                    return UNAVAILABLE
                if (not charge_run or generic) and data and (media == "application/json" or media.endswith("+json")):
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
