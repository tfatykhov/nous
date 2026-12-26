"""Owner routes require the owner's or the proxy's secret.

The owner reaches Nous through two front doors, and each holds one secret. The Telegram bot holds the owner's secret
(``NOUS_OWNER_ROUTE_SECRET``, in the bot's process only) and sends it as ``X-Nous-Owner-Secret``. The login proxy adds
its own secret as ``X-Nous-Proxy-Secret`` once the browser has signed in. This process holds only the SHA-256 of each
(``NOUS_OWNER_ROUTE_SECRET_SHA256``, ``NOUS_MCP_CLIENT_UI_SECRET_SHA256``), compared in constant time.

``OwnerGuard.protect`` wraps a route: a request that carries neither secret is answered 403 before its body or any id
is read. With neither digest set, every call to such a route is refused (fail closed); a paired device's token does not
depend on the digests, so what it grants still works. A call let in by the proxy's secret alone must have the media type
exactly ``application/json`` (415 otherwise), because the proxy adds its header to whatever the signed-in browser sends,
and a JSON body cannot be sent from another site without a preflight.

Four capabilities: ``owner`` (every guarded route), ``card_decision`` (the companion verbs registered with
``owner_proof=True``), ``companion`` (the companion's own calls) and ``chat`` (the owner's chat). ``GRANTS`` is the
whole rule of which proof grants which, with one more condition: a device holds ``chat`` only when the owner has allowed
that device (``Device.chat_allowed``, off by default). A paired device's token (``X-Nous-Device-Token``,
``nous/api/companion_devices.py``) grants ``card_decision`` and ``companion``, never ``owner``; only ``resolve``
(and ``decide``, ``grants`` and ``protect_chat``, which answer by it) looks one up, through the optional ``devices``
store, and without a store a device token grants nothing. Only header names are ever
logged, never a value.
"""

from __future__ import annotations

import functools
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nous.api.commitment_routes import OWNER_SECRET_HEADER, owner_secret_matches

__all__ = [
    "CARD_DECISION",
    "CHAT",
    "CHAT_NOT_ALLOWED",
    "CHAT_NOT_ALLOWED_CODE",
    "CHAT_NOT_ALLOWED_TEXT",
    "CHAT_PROOF_REQUIRED_CODE",
    "COMPANION",
    "DEVICE_TOKEN_HEADER",
    "DEVICE_TOKEN_PREFIX",
    "DEVICE_TOKEN_REJECTED",
    "DEVICE_TOKEN_REJECTED_CODE",
    "DEVICE_TOKEN_TEXT",
    "DEVICE_TOKEN_UNCHECKED",
    "GRANTS",
    "OWNER",
    "OWNER_SECRET_HEADER",
    "PROOF_NOT_CHECKED_CODE",
    "PROOF_NOT_CHECKED_TEXT",
    "PROXY_SECRET_HEADER",
    "Caller",
    "OwnerGuard",
    "device_caller_key",
    "device_token_well_formed",
    "json_media_type",
    "owner_secret_matches",
    "secret_digest",
]

logger = logging.getLogger(__name__)

PROXY_SECRET_HEADER = "X-Nous-Proxy-Secret"  # the name the MCP client routes read too
DEVICE_TOKEN_HEADER = "X-Nous-Device-Token"
DEVICE_TOKEN_MAX_CHARS = 200
DEVICE_TOKEN_REJECTED = "device_token_rejected"
DEVICE_TOKEN_UNCHECKED = "device_token_unchecked"  # the lookup failed: a fault, not a refusal of the token
# What a client is answered (403) when the device token it sent is held by no live device. A client shows the message
# as it is.
DEVICE_TOKEN_REJECTED_CODE = "DEVICE_TOKEN_REJECTED"
DEVICE_TOKEN_TEXT = "This device is no longer paired. Pair it again in the app's settings."
# A device token is this prefix and 256 random bits, URL-safe base64 without padding (43 characters).
DEVICE_TOKEN_PREFIX = "nd1_"
_DEVICE_TOKEN_RE = re.compile(r"nd1_[A-Za-z0-9_-]{43}")

# A live device the owner has not allowed to use the owner's chat (``Caller.refusal``), and what it is answered (403).
CHAT_NOT_ALLOWED = "device_chat_not_allowed"
CHAT_NOT_ALLOWED_CODE = "DEVICE_CHAT_NOT_ALLOWED"
CHAT_NOT_ALLOWED_TEXT = (
    "In the dashboard, open Integrations, scroll to Devices and switch on Chat with Nous for this device."
)
# A call with no proof at all, and a device the store could not look up.
CHAT_PROOF_REQUIRED_CODE = "OWNER_PROOF_REQUIRED"
CHAT_PROOF_REQUIRED_TEXT = "This needs the owner's sign-in. Use the web companion through the login page."
PROOF_NOT_CHECKED_CODE = "PROOF_NOT_CHECKED"
PROOF_NOT_CHECKED_TEXT = "Nous could not check this device. Try again."

# Capabilities, and which proof grants which. This table is the whole rule, but for the device's ``chat``, which
# ``resolve`` also asks of the device's own flag.
OWNER = "owner"
CARD_DECISION = "card_decision"
COMPANION = "companion"
CHAT = "chat"
GRANTS: dict[str, frozenset[str]] = {
    "owner": frozenset({OWNER, CARD_DECISION, COMPANION, CHAT}),
    "proxy": frozenset({OWNER, CARD_DECISION, COMPANION, CHAT}),
    "device": frozenset({CARD_DECISION, COMPANION, CHAT}),
}

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
CHAT_LOG_SECONDS = 60.0  # one line per (method, route, code, device) in this window for a refused chat call
_READS = frozenset({"GET", "HEAD"})

Handler = Callable[[Request], Awaitable[Response]]


def secret_digest(raw: object) -> str:
    """The setting as a lowercase hex SHA-256, or "" when it is not one (fail closed, and never a non-ASCII value
    in ``compare_digest``, which raises on one). The first field only: ``sha256sum`` prints the digest followed by
    "  -"."""
    fields = raw.split() if isinstance(raw, str) else []
    digest = fields[0].lower() if fields else ""
    return digest if _SHA256_HEX_RE.fullmatch(digest) else ""


def device_token_well_formed(value: object) -> bool:
    """Whether ``value`` has the shape of a device token, so that any other value is refused with no lookup."""
    return isinstance(value, str) and _DEVICE_TOKEN_RE.fullmatch(value) is not None


def device_caller_key(device_id: object) -> str:
    """The caller key of a device (its window in the action limiter)."""
    return f"device:{device_id}"


class Caller(NamedTuple):
    """Who a request proved to be, for one capability.

    ``granted``: whether it holds the capability. ``refusal``: ``DEVICE_TOKEN_REJECTED`` when a device token was
    presented and no live device has it (or it is not token-shaped), ``DEVICE_TOKEN_UNCHECKED`` when its lookup failed,
    ``CHAT_NOT_ALLOWED`` for a live device the owner has not allowed to chat (``device`` is set, ``granted`` is not),
    else None. ``proof``: ``"owner"``, ``"proxy"`` or ``"device"`` when one matched (a proxy-only call that is not
    JSON keeps ``"proxy"`` and is not granted), else None. ``device``: the device a token found."""

    granted: bool
    refusal: str | None = None
    proof: str | None = None
    device: Any | None = None

    @property
    def key(self) -> str:
        """``"owner"``, ``"proxy"``, ``"device:<id>"`` for a granted caller; ``"anonymous"`` for any other."""
        if not self.granted:
            return "anonymous"
        if self.proof == "device" and self.device is not None:
            return device_caller_key(self.device.id)
        return self.proof or "anonymous"


def json_media_type(content_type: str | None) -> bool:
    """Whether the media type is exactly ``application/json`` (parameters such as a charset aside). A substring match
    would pass ``text/plain; application/json``, which a page on another site can send with no preflight."""
    return (content_type or "").split(";")[0].strip().lower() == "application/json"


class OwnerGuard:
    """Did this request prove the owner: the digests, the check and the route wrapper."""

    def __init__(
        self, settings: Any, devices: Any | None = None, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._owner = secret_digest(getattr(settings, "owner_route_secret_sha256", ""))
        self._proxy = secret_digest(getattr(settings, "mcp_client_ui_secret_sha256", ""))
        self._browser = getattr(settings, "_browser_owner", False) is True and not (self._owner or self._proxy)
        self._devices = devices
        self._clock = clock
        self._chat_logged: dict[tuple[str, str, str, str], float] = {}

    @property
    def configured(self) -> bool:
        """Whether either digest is set (else every call to an ``owner`` route is refused)."""
        return bool(self._browser or self._owner or self._proxy)

    def proof(self, request: Request) -> str | None:
        """``"owner"`` when the owner's header matches its digest, else ``"proxy"`` when the proxy's does, else None.
        Never reads a device token."""
        if self._browser and request.scope.get("nous.browser_owner") is True:
            return "proxy"
        if owner_secret_matches(request.headers.get(OWNER_SECRET_HEADER), self._owner):
            return "owner"
        if owner_secret_matches(request.headers.get(PROXY_SECRET_HEADER), self._proxy):
            return "proxy"
        return None

    def allows(self, request: Request) -> bool:
        """Whether the request carries the owner's or the proxy's secret."""
        return self.proof(request) is not None

    @staticmethod
    def _proxy_media_ok(request: Request) -> bool:
        # Raw chat uploads require a header a cross-origin form cannot set. Other writes remain JSON-only.
        if (
            request.method == "POST"
            and request.url.path == "/conversation/files"
            and request.headers.get("x-nous-filename")
        ):
            return True
        return request.method in _READS or json_media_type(request.headers.get("content-type"))

    async def decide(self, request: Request, capability: str) -> tuple[bool, str | None]:
        """``resolve``'s answer as ``(granted, refusal)``."""
        caller = await self.resolve(request, capability)
        return caller.granted, caller.refusal

    async def grants(self, request: Request, capability: str) -> bool:
        """Whether the request holds ``capability``."""
        return (await self.decide(request, capability))[0]

    async def resolve(self, request: Request, capability: str) -> Caller:
        """Who the request proved to be, and whether that holds ``capability``.

        The owner's or the proxy's secret first (``proof``; proxy writes require JSON or the upload header). Then:
        a request that sent either secret header and matched neither is refused with no device lookup, even when it
        also carries a valid device token. Otherwise a device token, for a capability a device holds: one longer than
        200 characters is a plain refusal and one that is not token-shaped is ``DEVICE_TOKEN_REJECTED``, both with no
        lookup; a store error is ``DEVICE_TOKEN_UNCHECKED``, logged by its class; a token no live device has is
        ``DEVICE_TOKEN_REJECTED``."""
        proof = self.proof(request)
        if proof is not None:
            granted = capability in GRANTS[proof] and (proof != "proxy" or self._proxy_media_ok(request))
            return Caller(granted, None, proof, None)
        if any(request.headers.get(name) is not None for name in (OWNER_SECRET_HEADER, PROXY_SECRET_HEADER)):
            return Caller(False)
        if capability not in GRANTS["device"] or self._devices is None:
            return Caller(False)
        token = request.headers.get(DEVICE_TOKEN_HEADER)
        if not token or len(token) > DEVICE_TOKEN_MAX_CHARS:
            return Caller(False)
        if not device_token_well_formed(token):
            return Caller(False, DEVICE_TOKEN_REJECTED)
        try:
            device = await self._devices.verify(token)
        except Exception as exc:
            # The class only: an error's text could repeat what it was given.
            logger.warning("a %s could not be checked (%s)", DEVICE_TOKEN_HEADER, type(exc).__name__)
            return Caller(False, DEVICE_TOKEN_UNCHECKED)
        if not device:
            return Caller(False, DEVICE_TOKEN_REJECTED)
        if capability == CHAT and getattr(device, "chat_allowed", False) is not True:
            return Caller(False, CHAT_NOT_ALLOWED, "device", device)
        return Caller(True, None, "device", device)

    def protect(self, handler: Handler, path: str) -> Handler:
        """``handler`` behind the ``owner`` capability: 403 without the owner's or the proxy's secret, 415 for a
        proxy-only call that is not JSON, both before the body is read. Never looks a device up. ``path`` is the
        route's template: a refusal logs it, never the path the caller sent."""

        @functools.wraps(handler)
        async def guarded(request: Request) -> Response:
            proof = self.proof(request)
            if proof is None or OWNER not in GRANTS[proof]:
                logger.warning(
                    "refused %s %s: no valid %s or %s",
                    request.method,
                    path,
                    OWNER_SECRET_HEADER,
                    PROXY_SECRET_HEADER,
                )
                return JSONResponse({"error": "forbidden"}, status_code=403)
            if proof == "proxy" and not self._proxy_media_ok(request):
                return JSONResponse({"error": "Content-Type must be application/json"}, status_code=415)
            return await handler(request)

        guarded.owner_guarded = True  # type: ignore[attr-defined]  # the route-table tests read it
        return guarded

    def route(self, path: str, handler: Handler, *, methods: list[str]) -> Route:
        """A ``Route`` at ``path`` for ``handler`` behind ``protect``."""
        return Route(path, self.protect(handler, path), methods=methods)

    def protect_chat(self, handler: Handler, path: str) -> Handler:
        """``handler`` behind the ``chat`` capability: the owner's or the proxy's secret, or the token of a device the
        owner has allowed. Before the body is read: 403 ``OWNER_PROOF_REQUIRED`` without a proof, 403
        ``DEVICE_TOKEN_REJECTED`` for a token no live device holds, 403 ``DEVICE_CHAT_NOT_ALLOWED`` for a live device
        not allowed, 415 for missing proxy write headers, 503 ``PROOF_NOT_CHECKED`` when the device store failed.
        The caller is left in ``request.state.caller`` for the handler. A device call needs no JSON type. ``path`` is
        the route's template, as for ``protect``."""

        @functools.wraps(handler)
        async def guarded(request: Request) -> Response:
            caller = await self.resolve(request, CHAT)
            if not caller.granted:
                return self.chat_refusal(request, caller, path)
            request.state.caller = caller
            return await handler(request)

        guarded.chat_guarded = True  # type: ignore[attr-defined]  # the route-table tests read it
        return guarded

    def chat_route(self, path: str, handler: Handler, *, methods: list[str]) -> Route:
        """A ``Route`` at ``path`` for ``handler`` behind ``protect_chat``."""
        return Route(path, self.protect_chat(handler, path), methods=methods)

    def chat_refusal(self, request: Request, caller: Caller, path: str) -> Response:
        """The answer to a call that does not hold ``chat``. Logs the route's template and a device id, no value, at
        most once per method, route, code and device in ``CHAT_LOG_SECONDS``."""
        if caller.proof == "proxy" and not self._proxy_media_ok(request):
            return JSONResponse({"error": "Content-Type must be application/json"}, status_code=415)
        if caller.refusal == DEVICE_TOKEN_UNCHECKED:
            return JSONResponse(
                {"error": {"code": PROOF_NOT_CHECKED_CODE, "message": PROOF_NOT_CHECKED_TEXT}}, status_code=503
            )
        code, message = CHAT_PROOF_REQUIRED_CODE, CHAT_PROOF_REQUIRED_TEXT
        if caller.refusal == DEVICE_TOKEN_REJECTED:
            code, message = DEVICE_TOKEN_REJECTED_CODE, DEVICE_TOKEN_TEXT
        elif caller.refusal == CHAT_NOT_ALLOWED:
            code, message = CHAT_NOT_ALLOWED_CODE, CHAT_NOT_ALLOWED_TEXT
        device = str(caller.device.id) if caller.device is not None else "none"
        key = (request.method, path, code, device)
        now = self._clock()
        # What is past the window is dropped here, so this holds one minute's keys: live devices times the four routes.
        self._chat_logged = {k: at for k, at in self._chat_logged.items() if now - at < CHAT_LOG_SECONDS}
        if key not in self._chat_logged:
            self._chat_logged[key] = now
            logger.info("refused %s %s: %s (device %s)", *key)
        return JSONResponse({"error": {"code": code, "message": message}}, status_code=403)
