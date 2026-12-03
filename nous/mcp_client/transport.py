"""F112 MCP client: the one module that opens sessions with the MCP SDK's client (``oauth.py`` imports only the
SDK's auth models and helpers).

``open_session`` opens a streamable-HTTP ``ClientSession`` over an HTTP client that:

- connects only to public addresses: ``_GuardedBackend`` resolves the host when a connection is opened, refuses it
  when any address is private, loopback, link-local, multicast, unspecified, reserved or a cloud metadata address,
  and dials the address it checked, so a DNS answer that changes between the check and the connect cannot steer it
  (TLS still verifies the certificate against the host name). A host in ``allow_private_hosts`` is not checked;
- opens an http URL only for a host in ``allow_private_hosts`` (``check_url``): to it, requests and the stored
  credential travel unencrypted. Every other server is https;
- follows no redirect itself (``follow_redirects`` is off). The SDK (1.30) follows a redirect on its own when it
  stays on the server URL's origin and keeps the method (307 or 308 for a POST), and it counts http to https on the
  same host and default ports as that origin. So the client holds the rule itself (``_PinnedTransport``): a session's
  client sends a request only to the server URL's own scheme, host and port, and the sign-in client only to https.
  Anything else is refused before a connection is opened, whatever a redirect or the SDK asks for. Each request it
  sends, a followed one included, opens its connection through the guard above;
- ignores proxy settings from the environment: through a proxy, the address checked would be the proxy's;
- stops reading a response body past ``NOUS_MCP_CLIENT_MAX_RESPONSE_BYTES`` (``_LimitedTransport``);
- with ``auth`` (the manager's ``_ServerAuth``), sets the server's stored credentials on each request it sends to
  the server URL's own origin, and on no other. Without it, the session has no authentication.

Logging: the HTTP client's INFO line names every request URL, so it is dropped for the hosts this client opened
(``_QuietMcpRequests`` on the ``httpx`` logger; httpcore logs only at DEBUG); the SDK's streamable-HTTP logger, which
logs the session id at INFO, is raised to WARNING; and the SDK's WARNING-and-above lines are rewritten to a fixed
text (``_WithholdServerText``), since they quote what a server sent. A secret in a URL's path is not supported.

SDK symbols used (``mcp`` 1.30): ``mcp.client.session.ClientSession`` (``initialize``, ``send_request``,
``list_tools(params=)``), ``mcp.client.streamable_http.streamable_http_client(url, http_client=)``,
``mcp.shared.exceptions.McpError`` and ``mcp.types`` (``ClientRequest``, ``CallToolRequest``,
``CallToolRequestParams``, ``CallToolResult``, ``PaginatedRequestParams``, ``Tool``, ``CONNECTION_CLOSED``).
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import httpx
import mcp
from mcp import types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError

from nous.mcp_client.bridge import ServerErrorReply
from nous.security.guarded_http import BlockedAddress as BlockedAddress
from nous.security.guarded_http import ResponseTooLarge, check_url, guarded_client
from nous.security.guarded_http import _GuardedBackend as _GuardedBackend
from nous.security.guarded_http import _LimitedTransport as _LimitedTransport
from nous.security.guarded_http import _PinnedTransport as _PinnedTransport
from nous.security.guarded_http import is_public_address as is_public_address
from nous.security.guarded_http import origin_of as origin_of
from nous.security.guarded_http import quiet_requests as quiet_requests
from nous.security.guarded_http import vetted_addresses as vetted_addresses

DEFAULT_MAX_RESPONSE_BYTES = 2_000_000  # NOUS_MCP_CLIENT_MAX_RESPONSE_BYTES's default
# The code the SDK (1.26) gives the error it makes when the server answers 404 to a session ("Session terminated").
_SESSION_TERMINATED = 32600
# Hosts this client opened a session with: their request lines are dropped from the httpx logger.
_QUIET_HOSTS: set[str] = set()
class _QuietMcpRequests(logging.Filter):
    """Drops the HTTP client's INFO request line (``HTTP Request: <method> <url> ...``) for a host in
    ``_QUIET_HOSTS``, in either form (``URL.host`` decodes an ``xn--`` host to Unicode; ``raw_host`` keeps it as
    sent). Other hosts' lines, which the rest of Nous keeps, pass."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) > 1 and isinstance(args[1], httpx.URL):
            url = args[1]
            hosts = {url.host.lower(), url.raw_host.decode("ascii", "replace").lower()}
            return not hosts & _QUIET_HOSTS
        return True


_MCP_PACKAGE_DIR = os.path.normcase(os.path.dirname(os.path.abspath(mcp.__file__))) + os.sep


class _WithholdServerText(logging.Filter):
    """Rewrites a WARNING-or-above line the MCP SDK writes to a fixed text: such lines quote what a server sent
    ("Failed to validate notification: ... Message was: ...", "Unknown SSE event: ..."), and a traceback can carry
    the URL. Records from other code pass unchanged. Attached to the SDK's client loggers (``mcp.client.
    streamable_http`` and ``client``, the SDK's name for ``mcp.client.session``) and to the root logger, which
    ``mcp.shared.session`` writes to directly; a filter on a logger sees only the records made on that logger."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING and os.path.normcase(record.pathname).startswith(_MCP_PACKAGE_DIR):
            record.msg = "MCP SDK %s at %s:%d (its text is withheld: it can quote what a server sent)"
            record.args = (record.levelname, record.module, record.lineno)
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


logging.getLogger("httpx").addFilter(_QuietMcpRequests())
logging.getLogger("mcp.client.streamable_http").setLevel(logging.WARNING)  # it logs the session id at INFO
for _logger_name in ("mcp.client.streamable_http", "client", ""):
    logging.getLogger(_logger_name).addFilter(_WithholdServerText())


def is_server_error(exc: BaseException) -> bool:
    """True when ``exc`` is a JSON-RPC error the server answered with: the call failed and the session is still
    good. False for a closed connection or a terminated session (the SDK reports both as ``McpError`` too) and for
    every other exception."""
    if not isinstance(exc, McpError):
        return False
    error = exc.error
    return error.code not in (types.CONNECTION_CLOSED, _SESSION_TERMINATED) and error.message != "Session terminated"


class McpSession:
    """An open session, reduced to the two requests the client makes."""

    def __init__(self, session: ClientSession) -> None:
        self._session = session

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        """``tools/call`` sent as a plain request. Not ``ClientSession.call_tool``: that checks a result's structured
        content against the server's output schema with jsonschema (listing the tools first when it has not), and a
        server's schema can name a ``$ref`` URL that would be fetched outside the address guard or a pattern that
        stalls the event loop. A JSON-RPC error from the server raises ``ServerErrorReply`` with its code."""
        request = types.ClientRequest(
            types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
        )
        try:
            return await self._session.send_request(request, types.CallToolResult)
        except McpError as exc:
            if is_server_error(exc):
                raise ServerErrorReply(exc.error.code) from None  # the server's message stays out
            raise

    async def list_tools(self) -> list[types.Tool]:
        """Every tool the server lists, across pages."""
        tools: list[types.Tool] = []
        cursor: str | None = None
        while True:
            params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
            result = await self._session.list_tools(params=params)
            tools.extend(result.tools)
            cursor = result.nextCursor
            if not cursor:
                return tools


async def _end_on_transport_error(message: Any) -> None:
    """The session's message handler. A JSON response past the limit reaches it as ``ResponseTooLarge`` (the SDK
    cannot tie it to its request): raising it ends the session, so the calls waiting on it fail at once
    (``CONNECTION_CLOSED``) instead of at their timeout. Every other message is ignored, as by default: a late reply
    to a call that timed out also arrives here (an unknown request id), and must not end the session the other calls
    share. An event-stream response past the limit never reaches here (the SDK ends that stream quietly): its call
    fails at its timeout."""
    if isinstance(message, ResponseTooLarge):
        raise message


@asynccontextmanager
async def open_session(
    url: str,
    allow_private_hosts: frozenset[str],
    *,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    auth: httpx.Auth | None = None,
) -> AsyncIterator[McpSession]:
    """An initialized session with the server at ``url``, closed on exit, every request of it run through ``auth``
    (per request, not fixed at connect). Enter and leave it in ONE task: the SDK's task groups require it."""
    await check_url(url, allow_private_hosts, http_hosts=allow_private_hosts)
    _QUIET_HOSTS.add((urlsplit(url).hostname or "").lower())
    async with guarded_client(allow_private_hosts, max_response_bytes, auth=auth, origin=url) as client:
        async with _session_over(client, url) as session:
            yield session


@asynccontextmanager
async def _session_over(client: httpx.AsyncClient, url: str) -> AsyncIterator[McpSession]:
    """An initialized session with the server at ``url`` over ``client`` (``open_session`` passes the guarded one)."""
    async with streamable_http_client(url, http_client=client) as (read_stream, write_stream, _session_id):
        async with ClientSession(read_stream, write_stream, message_handler=_end_on_transport_error) as session:
            await session.initialize()
            yield McpSession(session)
