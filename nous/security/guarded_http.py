"""Bounded HTTP connections to vetted addresses, with TLS and credentials pinned to the configured origin."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, cast
from urllib.parse import urlsplit

import httpcore
import httpx

from nous.api.safe_fetch import is_public_address as _is_public

_METADATA_ADDRESSES = frozenset({ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254")})
# A request gets 30 seconds, or five minutes between events of a server-sent stream.
_HTTP_TIMEOUT = httpx.Timeout(30.0, read=300.0)
# Suppress HTTP traces during credentialed service requests and OAuth exchanges.
_QUIET_SCOPE: ContextVar[bool] = ContextVar("guarded_http_quiet_requests", default=False)


# Whitespace, a backslash or a control character anywhere in a URL: parsers disagree on them (a browser reads a
# backslash as a slash), so the host one shows could differ from the host one opens.
_UNSAFE_URL_CHARS = re.compile(r"[\s\\\x00-\x1f\x7f]")


def url_chars_problem(url: str) -> str | None:
    """Why ``url``'s characters cannot be used (whitespace, a backslash or a control character anywhere in it), or
    None. Part of ``url_problem``; also applied whole to a provider's authorization endpoint, whose query
    ``url_problem`` does not see."""
    if _UNSAFE_URL_CHARS.search(url):
        return "the URL may not carry whitespace, backslashes or control characters"
    return None


class BlockedAddress(Exception):
    """A URL or host the address guard refused before connecting."""


def _url_problem(url: str, http_host_ok: Callable[[str], bool]) -> str | None:
    if not isinstance(url, str):  # a provider's document may give anything
        return "not a valid URL"
    chars = url_chars_problem(url)
    if chars is not None:
        return chars
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError for a port that is not a number in range
    except ValueError:
        return "not a valid URL"
    # The scheme as written, in lower case: what the table's check compares (an upper-case one would pass here and
    # fail there, after the server had been asked for its tools).
    if not url.startswith("https://") and not (url.startswith("http://") and http_host_ok(parts.hostname or "")):
        return "only https URLs are accepted"
    if not parts.hostname:
        return "the URL has no host"
    if parts.username is not None or parts.password is not None:
        return "the URL may not carry a user name or password"
    if parts.query or parts.fragment:
        return "the URL may not carry a query string or fragment"
    return None


def url_problem(url: str, http_hosts: frozenset[str] = frozenset()) -> str | None:
    """Why a client may not open ``url``, or None for an allowed URL.

    https, with a host, and with no user, password, query string or fragment: those are where a credential
    would sit, and the HTTP client logs every request URL at INFO. No whitespace, backslash or control character
    anywhere (``url_chars_problem``). The answer never repeats the URL.

    Plain HTTP is accepted only for an explicitly allowed lowercase host. The default is HTTPS only.
    """
    return _url_problem(url, http_hosts.__contains__)


def row_url_problem(url: str) -> str | None:
    """Why ``url`` cannot be stored as a server's address, or None when it can: ``url_problem`` with http accepted
    for any host. A stored http server whose host has left ``NOUS_MCP_CLIENT_ALLOW_PRIVATE_HOSTS`` must still load,
    so the owner can see and remove it; it is refused when a session is opened."""
    return _url_problem(url, lambda _host: True)


def _allow_request_record(_record: logging.LogRecord) -> bool:
    # DEBUG response traces contain all headers (a provider can echo its request credential there).
    return not _QUIET_SCOPE.get()


for _http_logger in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2"):
    logging.getLogger(_http_logger).addFilter(_allow_request_record)

def is_public_address(ip: str) -> bool:
    """Whether ``ip`` is a public unicast address, by the rule web_fetch uses (``safe_fetch.is_public_address``);
    anything that does not parse is not public."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return _is_public(addr) and addr not in _METADATA_ADDRESSES


async def _resolve(host: str, port: int) -> list[str]:
    """Every address ``host`` resolves to."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def vetted_addresses(host: str, port: int, allow_private_hosts: frozenset[str]) -> list[str]:
    """The addresses to dial for ``host``: all it resolves to, each one public, or ``[host]`` itself (unresolved)
    when it is in ``allow_private_hosts``. Raises ``BlockedAddress`` when any address is not public."""
    if host.lower() in allow_private_hosts:
        return [host]
    addresses = await _resolve(host, port)
    if not addresses or not all(is_public_address(address) for address in addresses):
        raise BlockedAddress(f"{host} resolves to an address that is not public")
    return addresses


async def check_url(url: str, allow_private_hosts: frozenset[str], *, http_hosts: frozenset[str] = frozenset()) -> None:
    """Raise ``BlockedAddress`` unless ``url`` is a URL the client may open (``url_problem``) whose host resolves
    only to public addresses (or is in ``allow_private_hosts``). An http URL is refused unless its host is in
    ``http_hosts``: ``open_session`` alone passes the allow list there, so a provider's endpoint (``oauth``) is
    https whatever the list holds."""
    problem = url_problem(url, http_hosts)
    if problem is not None:
        raise BlockedAddress(problem)
    parts = urlsplit(url)
    port = parts.port or (80 if parts.scheme == "http" else 443)
    await vetted_addresses(parts.hostname or "", port, allow_private_hosts)


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """The connection pool's network backend: resolves and checks the host, then dials a checked address."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend, allow_private_hosts: frozenset[str]) -> None:
        self._inner = inner
        self._allow = allow_private_hosts

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        async with asyncio.timeout(timeout):
            addresses = await vetted_addresses(host, port, self._allow)
        for address in addresses[:-1]:  # the next address when one cannot be reached (an IPv6 route that is missing)
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                continue
        return await self._inner.connect_tcp(
            addresses[-1], port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedAddress("a Unix socket is not an MCP server address")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def origin_of(url: httpx.URL) -> tuple[str, str, int | None]:
    """A URL's scheme, host as sent (an ``xn--`` host stays encoded) and port (None for the scheme's default)."""
    port = None if url.port == {"https": 443, "http": 80}.get(url.scheme) else url.port
    return url.scheme, url.raw_host.decode("ascii", "replace").lower(), port


class _PinnedTransport(httpx.AsyncBaseTransport):
    """The last check before a request leaves. With ``origin`` (a server's session): only a request to that scheme,
    host and port, so a redirect cannot move a session, or the credential its requests carry, from http to https,
    to another port or to another host. Without (the sign-in client): only https."""

    def __init__(self, inner: httpx.AsyncBaseTransport, origin: tuple[str, str, int | None] | None) -> None:
        self._inner = inner
        self._origin = origin

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._origin is None:
            if request.url.scheme != "https":
                raise BlockedAddress("only https URLs are accepted")
        elif origin_of(request.url) != self._origin:
            raise BlockedAddress("a request to another address than the server's own was refused")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class ResponseTooLarge(Exception):
    """A response body passed the client's limit (``NOUS_MCP_CLIENT_MAX_RESPONSE_BYTES``), or came compressed."""


class _LimitedStream(httpx.AsyncByteStream):
    """A response body that raises ``ResponseTooLarge`` once more than ``limit`` bytes have arrived."""

    def __init__(self, inner: httpx.AsyncByteStream, limit: int) -> None:
        self._inner = inner
        self._limit = limit

    async def __aiter__(self) -> AsyncIterator[bytes]:
        seen = 0
        async for chunk in self._inner:
            seen += len(chunk)
            if seen > self._limit:
                raise ResponseTooLarge(f"a response passed {self._limit} bytes")
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


class _LimitedTransport(httpx.AsyncBaseTransport):
    """Bounds every response body before anything parses it, for a JSON response and for an event stream alike
    (an event stream counts all its events). The client asks for uncompressed bodies, and a compressed one is
    refused, so the bytes counted are the bytes parsed."""

    def __init__(self, inner: httpx.AsyncBaseTransport, limit: int) -> None:
        self._inner = inner
        self._limit = limit

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        if response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
            await response.aclose()
            raise ResponseTooLarge("the server compressed a response the client asked for uncompressed")
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            stream=_LimitedStream(cast(httpx.AsyncByteStream, response.stream), self._limit),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


@contextmanager
def quiet_requests() -> Iterator[None]:
    """Suppress request and response traces in this task while it handles service credentials."""
    token = _QUIET_SCOPE.set(True)
    try:
        yield
    finally:
        _QUIET_SCOPE.reset(token)


def guarded_client(
    allow_private_hosts: frozenset[str],
    max_response_bytes: int,
    *,
    auth: httpx.Auth | None = None,
    timeout: httpx.Timeout | float = _HTTP_TIMEOUT,
    origin: str | None = None,
) -> httpx.AsyncClient:
    """An HTTP client whose every connection goes through ``_GuardedBackend``, whose every response body is bounded
    (``_LimitedTransport``), that follows no redirect itself (the SDK follows a same-origin one on its own, through
    this client), reads no proxy from the environment and runs ``auth`` on every request it sends. With ``origin``
    (a server's URL) it sends requests to that URL's scheme, host and port only; without, to https only
    (``_PinnedTransport``). Fails closed (RuntimeError) when the installed httpx no longer exposes the pool's network
    backend. The OAuth client (PR 2d) is one of these with no ``auth``, no ``origin`` and a 10 s ``timeout``."""
    transport = httpx.AsyncHTTPTransport(retries=0)
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        raise RuntimeError("the HTTP address guard cannot be installed on this httpx version")
    pool._network_backend = _GuardedBackend(pool._network_backend, allow_private_hosts)
    return httpx.AsyncClient(
        transport=_PinnedTransport(
            _LimitedTransport(transport, max_response_bytes), None if origin is None else origin_of(httpx.URL(origin))
        ),
        follow_redirects=False,
        trust_env=False,
        timeout=timeout,
        headers={"Accept-Encoding": "identity"},
        auth=auth,
    )


@asynccontextmanager
async def public_service_client(url: str, max_response_bytes: int, timeout_seconds: float) -> AsyncIterator[httpx.AsyncClient]:
    """Open a credentialed service client on one HTTPS origin, with no private-host exceptions."""
    with quiet_requests():
        await check_url(url, frozenset())
        async with guarded_client(frozenset(), max_response_bytes, timeout=timeout_seconds, origin=url) as client:
            yield client
