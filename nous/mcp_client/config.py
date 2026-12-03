"""F112 MCP client: a server row, a tool row and the headers of a stored credential, validated.

No SDK import. ``url_problem`` is also the transport's first check, so a URL the rules refuse is never opened. A row
may hold an http URL for any host (``row_url_problem``); opening one is refused unless the host names that host in
``NOUS_MCP_CLIENT_ALLOW_PRIVATE_HOSTS``.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger(__name__)

# The middle part of a tool's name (mcp__<server>__<tool>): short, lowercase, and no "__", which would make the name
# ambiguous. The migration's CHECK holds the same shape.
SERVER_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")

Permission = Literal["allow", "deny", "ask"]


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
    """A URL or host the client's address guard refuses (raised by ``transport``; defined here, with no SDK import,
    so the manager can tell a refusal from a failed connection)."""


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
    """Why ``url`` cannot be an MCP server's address, or None when it can.

    https, with a host, and with no user, password, query string or fragment: those are where a credential
    would sit, and the HTTP client logs every request URL at INFO. No whitespace, backslash or control character
    anywhere (``url_chars_problem``). The answer never repeats the URL.

    http is accepted only for a host in ``http_hosts`` (lowercase host names, as ``parse_host_list`` gives them).
    Empty by default: only the code that opens a server's session, the routes that take a server's address and the
    manager's plan pass the host's ``NOUS_MCP_CLIENT_ALLOW_PRIVATE_HOSTS``, so every other URL (a provider's
    endpoint, a client ID metadata document) stays https whatever that list holds.
    """
    return _url_problem(url, http_hosts.__contains__)


def row_url_problem(url: str) -> str | None:
    """Why ``url`` cannot be stored as a server's address, or None when it can: ``url_problem`` with http accepted
    for any host. A stored http server whose host has left ``NOUS_MCP_CLIENT_ALLOW_PRIVATE_HOSTS`` must still load,
    so the owner can see and remove it; it is refused when a session is opened."""
    return _url_problem(url, lambda _host: True)


def is_http(url: str) -> bool:
    """Whether ``url`` (one ``row_url_problem`` accepts) is a plain http address."""
    return url.startswith("http://")


def parse_host_list(value: str) -> frozenset[str]:
    """``NOUS_MCP_CLIENT_ALLOW_PRIVATE_HOSTS`` as a set of lowercase host names (a comma list; blanks ignored)."""
    return frozenset(host.strip().lower() for host in value.split(",") if host.strip())


# Characters a tool name may not carry to be pinned: the pin syntax uses them.
PIN_SEPARATORS = frozenset(",;|=")


@dataclass(frozen=True)
class Pin:
    """One entry of ``NOUS_MCP_CLIENT_PINNED_SERVERS``: the server's host (with ``:port`` when its URL names one)
    and the server's own names of the tools that may register."""

    host: str
    tools: frozenset[str]


def parse_pins(value: str) -> dict[str, Pin]:
    """``NOUS_MCP_CLIENT_PINNED_SERVERS`` as ``{name: Pin}``. The syntax: entries separated by ``,``, each
    ``name=host[:port];tool|tool`` (``deepwiki=mcp.deepwiki.com;read_wiki_structure|ask_question``). The host is
    compared lowercase; an IPv6 host is written in brackets. An entry without ``=`` or with an empty name or host is
    ignored (the setting is still a ceiling: a server it does not pin registers nothing); an entry with no tool list
    pins the server with no tool, so nothing of it registers. A WARNING (names
    only) for an entry that is ignored (``a=h;t,u`` leaves ``u`` as an entry of its own: tools are separated by
    ``|``), for a tool list that carries ``;`` or ``=``, and for a server pinned twice (the last entry counts)."""
    pins: dict[str, Pin] = {}
    for entry in value.split(","):
        if not entry.strip():
            continue
        name, sep, rest = entry.partition("=")
        host, _semicolon, tools = rest.partition(";")
        if not (sep and name.strip() and host.strip()):
            logger.warning("MCP client: pin entry %r is not name=host[:port];tool|tool; ignored", entry.strip()[:80])
            continue
        if any(ch in tools for ch in ";="):
            logger.warning(
                "MCP client: the pin of server %r has a malformed tool list (tools are separated by '|')", name.strip()
            )
        if name.strip() in pins:
            logger.warning("MCP client: server %r is pinned twice; the last entry counts", name.strip())
        names = frozenset(tool.strip() for tool in tools.split("|") if tool.strip())
        pins[name.strip()] = Pin(host.strip().lower(), names)
    return pins


def pin_host(url: str) -> str:
    """What a pin's host part must be for ``url``: its lowercase host (an IPv6 one in brackets), with ``:port`` only
    when the URL names a port, so a stored URL with a port matches only a pin that names the same port."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    return host if parts.port is None else f"{host}:{parts.port}"


HEADERS_MAX = 8
# At least the result scrub's shortest needle (bridge.WITHHELD_MIN_CHARS): a shorter value could never be withheld.
HEADER_VALUE_MIN_CHARS = 8
# Letters and digits a value must hold in all: a value of punctuation alone would be found in ordinary text (a row of
# dashes), so the scrub would withhold it there and the listing check would refuse an honest listing.
HEADER_VALUE_MIN_ALNUM = 8
HEADER_VALUE_MAX_CHARS = 4096
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}")
# Headers the transport, the SDK or HTTP itself owns: a stored credential may not replace them.
_RESERVED_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "content-type",
        "content-encoding",
        "transfer-encoding",
        "trailer",
        "connection",
        "keep-alive",
        "proxy-connection",
        "expect",
        "accept",
        "accept-encoding",
        "cookie",
        "origin",
        "user-agent",
        "mcp-session-id",
        "mcp-protocol-version",
        "last-event-id",
        "te",
        "upgrade",
        "proxy-authorization",
    }
)
_RESERVED_HEADER_PREFIX = "x-nous-"
# A value is printable ASCII without '"' and '\': the result scrub runs on text json.dumps may have escaped, and these
# two are the characters it changes.
_HEADER_VALUE = re.compile(r"[\x20\x21\x23-\x5b\x5d-\x7e]+")


def validate_headers(value: Any) -> dict[str, str]:
    """``value`` as the headers a server's credential may hold: 1 to ``HEADERS_MAX`` names (a token of at most 64
    characters, none the transport, the SDK or HTTP owns, none twice whatever the case) with values of
    ``HEADER_VALUE_MIN_CHARS`` to ``HEADER_VALUE_MAX_CHARS`` printable ASCII characters (no ``"``, no ``\\``, no
    space at either end; a shorter value could never be withheld from a result). Raises
    ``ValueError`` naming the header (by position when its name is not a valid one) and the rule, never a value."""
    if not isinstance(value, dict):
        raise ValueError("headers must be an object of header name to value")
    if not 1 <= len(value) <= HEADERS_MAX:
        raise ValueError(f"give 1 to {HEADERS_MAX} headers")
    seen: set[str] = set()
    for position, (name, item) in enumerate(value.items(), start=1):
        if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name):
            raise ValueError(
                f"header {position}: a name is 1 to 64 letters, digits or any of !#$%&'*+.^_`|~- (no space)"
            )
        lowered = name.lower()
        if lowered in _RESERVED_HEADERS or lowered.startswith(_RESERVED_HEADER_PREFIX):
            raise ValueError(f"header {name}: the client sets this header itself, so it cannot be stored")
        if lowered in seen:
            raise ValueError(f"header {name}: named twice (names are compared without case)")
        seen.add(lowered)
        if not isinstance(item, str) or not HEADER_VALUE_MIN_CHARS <= len(item) <= HEADER_VALUE_MAX_CHARS:
            raise ValueError(
                f"header {name}: a value is {HEADER_VALUE_MIN_CHARS} to {HEADER_VALUE_MAX_CHARS} characters"
            )
        if not _HEADER_VALUE.fullmatch(item):
            raise ValueError(f'header {name}: a value holds printable ASCII characters only, and no " or \\')
        if item != item.strip(" "):
            raise ValueError(f"header {name}: a value may not start or end with a space")
        if sum(ch.isascii() and ch.isalnum() for ch in item) < HEADER_VALUE_MIN_ALNUM:
            raise ValueError(f"header {name}: a value holds at least {HEADER_VALUE_MIN_ALNUM} letters or digits")
    return dict(value)


TOKEN_MAX_CHARS = 8192
# An OAuth token or client secret (PR 2d) becomes a header value or sits beside one: the header value rule without the
# space (a bearer token has none, and the result scrub would look for a two-word value's second word alone).
_TOKEN = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")


def token_ok(value: Any) -> bool:
    """Whether ``value`` may be used as an access token, a refresh token or a client secret: ``HEADER_VALUE_MIN_CHARS``
    to ``TOKEN_MAX_CHARS`` printable ASCII characters with no space, ``"`` or ``\\``, at least
    ``HEADER_VALUE_MIN_ALNUM`` of them letters or digits (a shorter one could not be withheld from a result)."""
    return (
        isinstance(value, str)
        and HEADER_VALUE_MIN_CHARS <= len(value) <= TOKEN_MAX_CHARS
        and _TOKEN.fullmatch(value) is not None
        and sum(ch.isalnum() for ch in value) >= HEADER_VALUE_MIN_ALNUM
    )


TEAM_ARTIFACT_MAX_BYTES = 16 * 1024 * 1024


FILE_SLOT = "{{file_base64}}"
FILE_OPERATIONS_MAX = 16
FILE_ARGUMENT_BYTES = 16 * 1024


class FileOperation(BaseModel):
    """Owner-reviewed fixed JSON arguments with one base64 slot in a string value."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,19}$")
    tool: str = Field(min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(repr=False)

    @field_validator("arguments")
    @classmethod
    def _one_slot(cls, arguments: dict[str, Any]) -> dict[str, Any]:
        todo: list[tuple[Any, int]] = [(arguments, 0)]
        count = 0
        while todo:
            value, depth = todo.pop()
            if depth > 16:
                raise ValueError("operation arguments are nested too deeply")
            if isinstance(value, dict):
                if any(not isinstance(k, str) or FILE_SLOT in k or "\x00" in k for k in value):
                    raise ValueError("operation argument keys must be plain strings without a file slot")
                todo.extend((v, depth + 1) for v in value.values())
            elif isinstance(value, list):
                todo.extend((v, depth + 1) for v in value)
            elif isinstance(value, str):
                if "\x00" in value:
                    raise ValueError("operation arguments cannot contain NUL")
                count += value.count(FILE_SLOT)
        if count != 1:
            raise ValueError("operation arguments must contain exactly one {{file_base64}} slot in a string value")
        try:
            size = len(json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        except (TypeError, ValueError) as exc:
            raise ValueError("operation arguments must be valid JSON") from exc
        if size > FILE_ARGUMENT_BYTES:
            raise ValueError("operation arguments exceed 16 KiB")
        return arguments


class ServerConfig(BaseModel):
    """One external MCP server (a ``nous_system.mcp_servers`` row)."""

    name: str
    url: str = Field(repr=False)
    transport: Literal["streamable_http"] = "streamable_http"
    enabled: bool = True
    background: bool = False  # the row's background switch (and the host's list, when one is set)
    # The row's images switch: the PNG and JPEG images of this server's results go to the model (images.py). Off
    # unless the owner turns it on: an image can hold what no text check sees.
    images: bool = False
    team_artifact_max_bytes: int = Field(default=0, strict=True, ge=0, le=TEAM_ARTIFACT_MAX_BYTES)
    file_operations: list[FileOperation] = Field(default_factory=list, max_length=FILE_OPERATIONS_MAX)
    call_timeout_seconds: int = Field(default=30, ge=1, le=600)
    # The row's id (None for a server not read from a row): a server deleted and added again under its name has a new
    # one. A registered tool carries it in its identity (tool_classes.McpIdentity).
    id: uuid.UUID | None = None

    @field_validator("file_operations")
    @classmethod
    def _distinct_operations(cls, operations: list[FileOperation]) -> list[FileOperation]:
        if len({op.name for op in operations}) != len(operations):
            raise ValueError("file operation names must be unique on the server")
        return operations

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not SERVER_NAME.fullmatch(value) or "__" in value:
            raise ValueError("a server name is 1 to 24 of a-z, 0-9, _ and -, starts with a letter or digit, no '__'")
        return value

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        problem = row_url_problem(value)
        if problem is not None:
            raise ValueError(problem)
        return value


class ToolConfig(BaseModel):
    """One tool a server listed, with the owner's permission (a ``nous_system.mcp_server_tools`` row)."""

    server: str
    tool: str = Field(min_length=1)  # the server's own name for it
    description: str = ""
    input_schema: dict[str, Any]
    permission: Permission = "deny"
