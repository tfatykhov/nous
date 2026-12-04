"""Make one owner-configured, credentialed POST and return bounded output bytes."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from nous.integrations.service_credentials import ServiceDescriptor

ClientFactory = Callable[[str, int, float], AbstractAsyncContextManager[httpx.AsyncClient]]
INPUT_MAX_BYTES = 4096
# JSON fields next to the selected file count against a separate, fixed envelope allowance.
_JSON_OVERHEAD_BYTES = 64 * 1024


class ServiceRequestError(Exception):
    """A bounded, operator-safe failure. Never carries the service URL, credential, input, or response."""


def _fill(value: Any, text: str) -> Any:
    if isinstance(value, dict):
        return {k: _fill(v, text) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(item, text) for item in value]
    return text if value == "{{input}}" else value


def _media_type(value: str) -> str:
    return value.partition(";")[0].strip().lower()


def _extract(body: bytearray, service: ServiceDescriptor) -> bytes:
    if not service.response_path:
        return bytes(body)
    value = json.loads(body)
    parent = None
    for field in service.response_path.split("."):
        parent = value
        if isinstance(value, dict):
            value = value[field]
        elif isinstance(value, list) and field.isascii() and field.isdigit():
            value = value[int(field)]
        else:
            raise ValueError("invalid media path")
    if not isinstance(value, str):
        raise ValueError("invalid media value")
    if isinstance(parent, dict):
        for name in ("mimeType", "mime_type", "contentType", "content_type"):
            if name in parent and _media_type(parent[name]) != service.mime_type:
                raise ServiceRequestError("The service returned an unexpected media type.")
    if value.startswith("data:"):
        header, comma, value = value.partition(",")
        media, encoding = header[5:].rsplit(";", 1)
        if not comma or encoding.lower() != "base64" or _media_type(media) != service.mime_type:
            raise ServiceRequestError("The service returned an unexpected media type.")
    if len(value) > 4 * ((service.max_bytes + 2) // 3):
        raise ServiceRequestError("The service output exceeds the configured size limit.")
    data = base64.b64decode(value, validate=True)
    if len(data) > service.max_bytes:
        raise ServiceRequestError("The service output exceeds the configured size limit.")
    if base64.b64encode(data).decode("ascii") != value:
        raise ValueError("invalid base64")
    return data


async def request_output(descriptor: ServiceDescriptor, key: str, text: str, *, client_factory: ClientFactory) -> bytes:
    """Send only the fixed template with its text slot filled. The injected client enforces pinned public HTTPS."""
    if not isinstance(text, str) or len(text) > INPUT_MAX_BYTES:
        raise ServiceRequestError("The service input exceeds 4096 UTF-8 bytes.")
    limit = descriptor.max_bytes
    if descriptor.response_path:
        limit = 4 * ((limit + 2) // 3) + _JSON_OVERHEAD_BYTES
    try:
        if len(text.encode("utf-8")) > INPUT_MAX_BYTES:
            raise ServiceRequestError("The service input exceeds 4096 UTF-8 bytes.")
        async with asyncio.timeout(descriptor.timeout_seconds):
            async with client_factory(descriptor.url, limit, descriptor.timeout_seconds) as client:
                async with client.stream(
                    "POST",
                    descriptor.url,
                    headers={descriptor.auth_header: key},
                    json=_fill(descriptor.request_template, text),
                    follow_redirects=False,
                ) as response:
                    if not 200 <= response.status_code < 300:
                        raise ServiceRequestError("The service did not accept the request.")
                    media = _media_type(response.headers.get("Content-Type", ""))
                    if descriptor.response_path:
                        matches = media == "application/json" or media.endswith("+json")
                    else:
                        matches = media == descriptor.mime_type
                    if not matches or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise ServiceRequestError("The service returned an unexpected media type or encoding.")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(chunk) > limit - len(body):
                            raise ServiceRequestError("The service output exceeds the configured size limit.")
                        body.extend(chunk)
            data = await asyncio.to_thread(_extract, body, descriptor)
            # A provider can accidentally echo the auth header instead of its media. Withhold both a
            # complete header and the credential part of a scheme such as Bearer or Basic.
            if any(part.encode() in data for part in {key, key.split(maxsplit=1)[-1]} if part):
                raise ServiceRequestError("The service output contains credential data.")
            return data
    except ServiceRequestError:
        raise
    except TimeoutError:
        failure = "The service request timed out."
    except Exception:
        # Transport and parsing exceptions may contain URL, header, response bytes, or the input.
        failure = "The service request failed or its output was invalid."
    raise ServiceRequestError(failure)
