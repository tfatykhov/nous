"""Companion devices paired with this Nous by a code, each proving itself with its own token.

The owner opens a pairing (an 8-character code shown once on the dashboard) and types the code into the phone. The
phone redeems it and is given a device token (``nd1_`` and 256 random bits) in that one response. The token is
stored only as its SHA-256 (``nous_system.a2ui_devices``, migration 115), so it cannot be read back. The phone sends
it as ``X-Nous-Device-Token``; the owner guard looks it up (``OwnerGuard.resolve``) and a live device holds the
``card_decision`` and ``companion`` capabilities, never ``owner``, and ``chat`` once the owner has allowed that device
(``chat_allowed``, migration 161, off by default).

``DeviceStore`` keeps the devices of one agent. Revoking a device runs the revoke hooks (``revoke_hooks``): the
application ends the device's chat calls there and drops its window of the action limiter and its push installation. A
hook that fails is logged by its exception class and does not undo the revoke.

``PairingDesk`` holds the one open pairing, in memory only and as the code's digest: 8 characters of a 30-symbol
alphabet, five minutes, closed by five wrong tries. A restart forgets it. Redeeming is limited to 10 calls a minute
for the whole process; a call refused by that limit does not look at the code.

The routes (``build_device_routes``): ``POST /a2ui/devices/pairings``, ``GET /a2ui/devices``,
``DELETE /a2ui/devices/{id}`` and ``PUT /a2ui/devices/{id}/chat`` need the owner's or the proxy's secret;
``POST /a2ui/devices/redeem`` needs none (the code is the proof); ``POST /a2ui/devices/unpair`` needs the calling
device's own token.

Nothing here logs, raises or stores a token, a pairing code or a digest of either: an exception is logged by its
class only, because a database error's text can carry the statement's parameters. The redeem response that carries
a new token is the only response that does.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import json
import logging
import math
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any

import httpx
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr, StringConstraints, ValidationError, field_validator
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nous.a2ui.actions import OWNER_PROOF_TEXT
from nous.api.entry_gate import LOG_INTERVAL_SECONDS
from nous.api.owner_guard import (
    COMPANION,
    DEVICE_TOKEN_HEADER,
    DEVICE_TOKEN_PREFIX,
    DEVICE_TOKEN_REJECTED,
    DEVICE_TOKEN_REJECTED_CODE,
    DEVICE_TOKEN_TEXT,
    DEVICE_TOKEN_UNCHECKED,
    OWNER_SECRET_HEADER,
    PROOF_NOT_CHECKED_CODE,
    PROOF_NOT_CHECKED_TEXT,
    PROXY_SECRET_HEADER,
    Caller,
    OwnerGuard,
    device_token_well_formed,
    json_media_type,
)
from nous.events import Event
from nous.storage.models import A2uiDevice

__all__ = [
    "CODE_ALPHABET",
    "CODE_LENGTH",
    "CODE_MAX_MISSES",
    "CODE_TTL_SECONDS",
    "DEVICE_EVENT",
    "MAX_LIVE_DEVICES",
    "NAME_MAX_CHARS",
    "NOT_VALID",
    "REDEEM_PER_MINUTE",
    "CompanionProof",
    "Device",
    "DeviceLimitReached",
    "DeviceStore",
    "PairingDesk",
    "build_device_routes",
    "clean_name",
    "limit_lock_key",
    "token_digest",
]

logger = logging.getLogger(__name__)

MAX_LIVE_DEVICES = 10
NAME_MAX_CHARS = 60
LIST_REVOKED = 20  # the list shows the live devices and this many of the most recently revoked
LAST_SEEN_EVERY = timedelta(minutes=1)
# Letters and digits of any script, and these. Nothing a Telegram client turns into a link, a mention, a hashtag or a
# command in plain text (a dot would let "evil.com" through), and no markup character.
_NAME_MARKS = frozenset(" _'()-")
_NAME_DIGIT_RUN = 6  # a longer run of digits is cut: a Telegram client links a phone number in plain text
_NAME_SCAN_CHARS = 1000  # a longer value is cut before it is read
DEFAULT_NAME = "Android"
INSTALLATION_ID_MAX_CHARS = 100

# A pairing code: 8 characters of 30 symbols (no 0 1 I L O U), shown as two groups of four.
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 8
CODE_TTL_SECONDS = 300
CODE_MAX_MISSES = 5
_CODE_SCAN_CHARS = 64  # a longer value is malformed and is not read
REDEEM_PER_MINUTE = 10  # redeem calls a minute, for the whole process
_REDEEM_WINDOW_SECONDS = 60.0

DEVICE_EVENT = "companion_device_changed"
# Every refused redeem answers exactly this (with 404): a wrong, malformed, expired, used or closed code, or none open.
NOT_VALID = {"error": "that code is not valid"}
UNPROCESSABLE = {"error": "the request could not be processed"}
FORBIDDEN = {"error": "forbidden"}
TOO_MANY_DEVICES = {"error": "revoke a device first"}
NO_STORE = {"Cache-Control": "no-store"}

RevokeHook = Callable[["Device"], Awaitable[None]]
Handler = Callable[[Request], Awaitable[Response]]


@dataclass(frozen=True)
class Device:
    """A live device, as a lookup by its token found it."""

    id: uuid.UUID
    name: str
    installation_id: str
    chat_allowed: bool = False  # the owner has allowed it to use the owner's chat (migration 161)


def clean_name(value: object) -> str | None:
    """A device's name as shown: letters and digits (``str.isalnum``), a space and ``_ ' ( ) -``; a run of digits cut
    at six (so it cannot read as a phone number); whitespace collapsed to one space; at most 60 characters. Anything
    else is dropped. None when nothing is left or ``value`` is not text."""
    if not isinstance(value, str):
        return None
    kept = []
    digits = 0  # the length of the run of digits the last kept character ends
    for char in value[:_NAME_SCAN_CHARS]:
        if char.isspace():
            char = " "
        elif not (char.isalnum() or char in _NAME_MARKS):
            continue
        digits = digits + 1 if char.isdigit() else 0
        if digits <= _NAME_DIGIT_RUN:
            kept.append(char)
    name = " ".join("".join(kept).split())[:NAME_MAX_CHARS].strip()
    return name or None


def token_digest(token: str) -> str:
    """The lowercase hex SHA-256 of a device token: what the table stores."""
    return hashlib.sha256(token.encode()).hexdigest()


def limit_lock_key(agent_id: str) -> str:
    """The advisory-lock key under which ``DeviceStore.create`` counts an agent's live devices and inserts one."""
    return f"nous_companion_devices:{agent_id}"


class DeviceLimitReached(Exception):
    """``MAX_LIVE_DEVICES`` other devices are live: a device is revoked before another is paired."""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class DeviceStore:
    """The paired devices of one agent (``nous_system.a2ui_devices``). The database is read only when a method runs,
    so a lazy component or a stand-in is fine at construction."""

    def __init__(self, database: Any, agent_id: str) -> None:
        self._db = database
        self._agent_id = agent_id
        self.revoke_hooks: list[RevokeHook] = []

    async def create(self, name: str, installation_id: str) -> tuple[Device, str]:
        """A new device and its token, which is returned here and kept nowhere. In the same transaction a live device
        bound to the same installation is revoked (superseded); the revoke hooks then run for it.

        Raises ``DeviceLimitReached`` when ``MAX_LIVE_DEVICES`` other devices are live (the one superseded does not
        count). The count and the insert run under a transaction-level advisory lock keyed by the agent, so two
        creates at once cannot both pass it."""
        token = DEVICE_TOKEN_PREFIX + secrets.token_urlsafe(32)
        device = Device(id=uuid.uuid4(), name=name, installation_id=installation_id)
        async with self._db.session() as session:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": limit_lock_key(self._agent_id)}
            )
            others = (
                await session.execute(
                    select(func.count())
                    .select_from(A2uiDevice)
                    .where(
                        A2uiDevice.agent_id == self._agent_id,
                        A2uiDevice.revoked_at.is_(None),
                        A2uiDevice.installation_id != installation_id,
                    )
                )
            ).scalar_one()
            if others >= MAX_LIVE_DEVICES:
                raise DeviceLimitReached  # the session ends with a rollback, which releases the lock
            superseded = (
                await session.execute(
                    update(A2uiDevice)
                    .where(
                        A2uiDevice.agent_id == self._agent_id,
                        A2uiDevice.installation_id == installation_id,
                        A2uiDevice.revoked_at.is_(None),
                    )
                    .values(revoked_at=func.now())
                    .returning(A2uiDevice.id, A2uiDevice.name, A2uiDevice.installation_id)
                )
            ).all()
            session.add(
                A2uiDevice(
                    agent_id=self._agent_id,
                    id=device.id,
                    name=name,
                    token_sha256=token_digest(token),
                    installation_id=installation_id,
                )
            )
            await session.commit()
        for row in superseded:
            await self._run_hooks(Device(id=row.id, name=row.name, installation_id=row.installation_id))
        return device, token

    async def verify(self, token: object) -> Device | None:
        """The live device holding ``token``, or None. A value that is not token-shaped is None with no query. Writes
        ``last_seen_at`` when it is unset or more than a minute old. Nothing is cached between calls, so a revoke holds
        from the next one."""
        if not device_token_well_formed(token):
            return None
        assert isinstance(token, str)
        stale = or_(A2uiDevice.last_seen_at.is_(None), A2uiDevice.last_seen_at < func.now() - LAST_SEEN_EVERY)
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(
                        A2uiDevice.id,
                        A2uiDevice.name,
                        A2uiDevice.installation_id,
                        A2uiDevice.chat_allowed,
                        stale.label("stale"),
                    ).where(
                        A2uiDevice.agent_id == self._agent_id,
                        A2uiDevice.token_sha256 == token_digest(token),
                        A2uiDevice.revoked_at.is_(None),
                    )
                )
            ).one_or_none()
            if row is None:
                return None
            if row.stale:
                await session.execute(
                    update(A2uiDevice)
                    .where(A2uiDevice.agent_id == self._agent_id, A2uiDevice.id == row.id, stale)
                    .values(last_seen_at=func.now())
                )
                await session.commit()
        return Device(
            id=row.id, name=row.name, installation_id=row.installation_id, chat_allowed=row.chat_allowed is True
        )

    async def list_devices(self) -> list[dict[str, Any]]:
        """The live devices (oldest first) and the 20 most recently revoked: id, name, created_at, last_seen_at and
        revoked_at. Never a digest or an installation id."""
        columns = (
            A2uiDevice.id,
            A2uiDevice.name,
            A2uiDevice.created_at,
            A2uiDevice.last_seen_at,
            A2uiDevice.revoked_at,
            A2uiDevice.chat_allowed,
        )
        async with self._db.session() as session:
            live = (
                await session.execute(
                    select(*columns)
                    .where(A2uiDevice.agent_id == self._agent_id, A2uiDevice.revoked_at.is_(None))
                    .order_by(A2uiDevice.created_at, A2uiDevice.id)
                )
            ).all()
            revoked = (
                await session.execute(
                    select(*columns)
                    .where(A2uiDevice.agent_id == self._agent_id, A2uiDevice.revoked_at.is_not(None))
                    .order_by(A2uiDevice.revoked_at.desc(), A2uiDevice.id)
                    .limit(LIST_REVOKED)
                )
            ).all()
        return [
            {
                "id": str(row.id),
                "name": row.name,
                "created_at": _iso(row.created_at),
                "last_seen_at": _iso(row.last_seen_at),
                "revoked_at": _iso(row.revoked_at),
                "chat_allowed": row.chat_allowed is True and row.revoked_at is None,
            }
            for row in [*live, *revoked]
        ]

    async def revoke(self, device_id: object) -> bool | None:
        """Revoke a device once: True when this call revoked it, False when it already was, None when this agent has
        no such device (or the id is not a UUID). The revoke hooks run only when this call revoked it."""
        try:
            wanted = device_id if isinstance(device_id, uuid.UUID) else uuid.UUID(str(device_id))
        except ValueError:
            return None
        async with self._db.session() as session:
            row = (
                await session.execute(
                    update(A2uiDevice)
                    .where(
                        A2uiDevice.agent_id == self._agent_id,
                        A2uiDevice.id == wanted,
                        A2uiDevice.revoked_at.is_(None),
                    )
                    .values(revoked_at=func.now())
                    .returning(A2uiDevice.id, A2uiDevice.name, A2uiDevice.installation_id)
                )
            ).one_or_none()
            if row is None:
                known = (
                    await session.execute(
                        select(A2uiDevice.id).where(A2uiDevice.agent_id == self._agent_id, A2uiDevice.id == wanted)
                    )
                ).first()
                return False if known is not None else None
            await session.commit()
        await self._run_hooks(Device(id=row.id, name=row.name, installation_id=row.installation_id))
        return True

    async def set_chat_allowed(self, device_id: object, allowed: bool) -> str | None:
        """Allow or forbid a live device of this agent to use the owner's chat. The device's name, or None when this
        agent has no such live device (or the id is not a UUID). The one place the flag is written; pairing never
        calls it. Not cached: the next call of the device sees it."""
        try:
            wanted = device_id if isinstance(device_id, uuid.UUID) else uuid.UUID(str(device_id))
        except ValueError:
            return None
        async with self._db.session() as session:
            row = (
                await session.execute(
                    update(A2uiDevice)
                    .where(
                        A2uiDevice.agent_id == self._agent_id,
                        A2uiDevice.id == wanted,
                        A2uiDevice.revoked_at.is_(None),
                    )
                    .values(chat_allowed=allowed)
                    .returning(A2uiDevice.name)
                )
            ).one_or_none()
            await session.commit()
        return row.name if row is not None else None

    async def live_count(self) -> int:
        """How many devices are live."""
        async with self._db.session() as session:
            return int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(A2uiDevice)
                        .where(A2uiDevice.agent_id == self._agent_id, A2uiDevice.revoked_at.is_(None))
                    )
                ).scalar_one()
            )

    async def installation_bound(self, installation_id: str) -> bool:
        """Whether a live device holds ``installation_id``."""
        async with self._db.session() as session:
            found = (
                await session.execute(
                    select(A2uiDevice.id).where(
                        A2uiDevice.agent_id == self._agent_id,
                        A2uiDevice.installation_id == installation_id,
                        A2uiDevice.revoked_at.is_(None),
                    )
                )
            ).first()
        return found is not None

    async def run_if_unbound(self, installation_id: str, action: Callable[[AsyncSession], Awaitable[object]]) -> bool:
        """Await ``action(session)`` when no live device holds ``installation_id``, then commit; True when it ran.

        The check and ``action`` share one connection and one transaction, under the agent's device lock, the one
        ``create`` takes: a device for the same installation is stored either before the check (which then sees it,
        and ``action`` does not run) or after the commit (so nothing ``action`` did can undo anything done for it).
        ``action`` must do its work in the session it is given and not commit it; it opens no connection of its own,
        so this needs one connection of the pool, not two. If ``action`` raises, nothing it did is kept."""
        async with self._db.session() as session:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": limit_lock_key(self._agent_id)}
            )
            bound = (
                await session.execute(
                    select(A2uiDevice.id).where(
                        A2uiDevice.agent_id == self._agent_id,
                        A2uiDevice.installation_id == installation_id,
                        A2uiDevice.revoked_at.is_(None),
                    )
                )
            ).first()
            if bound is not None:
                return False
            await action(session)
            await session.commit()  # which also releases the lock
            return True

    async def _run_hooks(self, device: Device) -> None:
        """Run each revoke hook for ``device``. A hook that fails is logged at WARNING with its name, the device's id
        and the exception's class, and the next hook still runs. The revoke stands, and the failed hook is not retried:
        what it did not do (a push installation left registered, say) stays until a later revoke of a device on the
        same installation runs the hook again, or the owner removes it."""
        for hook in list(self.revoke_hooks):
            try:
                await hook(device)
            except Exception as exc:
                # The class only: an error's text could repeat what it was given.
                logger.warning(
                    "companion device %s: the revoke hook %s failed (%s): the revoke stands, the hook is not retried",
                    device.id,
                    getattr(hook, "__name__", "?"),
                    type(exc).__name__,
                )


# ---- proof for the card reads and the push registration ---------------------------------------------------------


REJECTED = {"error": {"code": DEVICE_TOKEN_REJECTED_CODE, "message": DEVICE_TOKEN_TEXT}}
NO_PROOF = {"error": {"code": "OWNER_PROOF_REQUIRED", "message": OWNER_PROOF_TEXT}}
# The device lookup failed. 5xx, not 403: the phone's push worker tries again on a 5xx and gives up on a 403.
# Only while the proof is required; never DEVICE_TOKEN_REJECTED, on which the app deletes its token. No Retry-After.
UNCHECKED = {"error": {"code": PROOF_NOT_CHECKED_CODE, "message": PROOF_NOT_CHECKED_TEXT}}


def _client(request: Request) -> str:
    """The kind of client by its User-Agent, a hint and never a proof: the Android app (OkHttp), a browser, or other."""
    agent = request.headers.get("user-agent", "").lower()
    return "app" if agent.startswith("okhttp/") else "browser" if agent.startswith("mozilla/") else "other"


def _missing(request: Request, caller: Caller) -> str:
    """Why ``caller`` was not granted, in fixed words."""
    if caller.refusal == DEVICE_TOKEN_REJECTED:
        return "a device token no paired phone holds"
    if caller.proof == "proxy":
        return "the proxy's secret, not JSON"
    if caller.refusal == DEVICE_TOKEN_UNCHECKED:
        return "a device token that was not checked"
    if any(name in request.headers for name in (OWNER_SECRET_HEADER, PROXY_SECRET_HEADER)):
        return "a secret that was not accepted"
    return "a device token that was not checked" if DEVICE_TOKEN_HEADER in request.headers else "no proof header"


class CompanionProof:
    """The card reads, the card calls and the push registration need the ``companion`` capability: the owner's or the
    login proxy's secret, or a paired phone's token.

    While ``companion_proof_required`` is off a call without it is answered and logged; on, it is refused with 403,
    or 503 when the device token could not be looked up.
    The setting is read at each use. A log line holds the method, the route's template, fixed words for what was
    missing and the kind of client, at most once in ``LOG_INTERVAL_SECONDS`` for each combination; never a header's
    value, an address or an id."""

    def __init__(self, settings: Any, guard: OwnerGuard, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._settings = settings
        self._guard = guard
        self._clock = clock
        self._logged: dict[tuple[str, ...], float] = {}
        self._revoked: set[uuid.UUID] = set()

    def needed(self, path: str) -> Callable[[Callable[[Request, Caller], Awaitable[Response]]], Handler]:
        """Decorates a handler, which is given the caller; checked before its body is read. ``path`` is the route's
        template."""

        def wrap(handler: Callable[[Request, Caller], Awaitable[Response]]) -> Handler:
            @functools.wraps(handler)
            async def checked(request: Request) -> Response:
                caller, refused = await self.admit(request, path)
                return refused if refused is not None else await handler(request, caller)

            checked.companion_proof = True  # type: ignore[attr-defined]  # the route-table tests read it
            return checked

        return wrap

    async def admit(self, request: Request, path: str) -> tuple[Caller, Response | None]:
        """The caller as of now, and the refusal when the proof is required and the caller has none. The card calls
        ask again once the body is there: it can arrive long after the check of the call."""
        caller = await self._guard.resolve(request, COMPANION)
        if caller.granted:
            return caller, None
        body, status = {
            DEVICE_TOKEN_REJECTED: (REJECTED, 403),
            DEVICE_TOKEN_UNCHECKED: (UNCHECKED, 503),
        }.get(caller.refusal or "", (NO_PROOF, 403))
        if path == "/a2ui/call":  # its errors ride in its own envelope
            body = {"version": "v1.0", "agentFunctionResponse": {"functionCallId": "", **body}}
        return caller, self._without(request, path, _missing(request, caller), body, status)

    def not_own(self, request: Request, path: str, caller: Caller, installation_id: str) -> Response | None:
        """The refusal of a phone that names another phone's installation. The owner and the proxy may name any."""
        if caller.device is None or caller.device.installation_id == installation_id.strip():
            return None
        return self._without(request, path, "another phone's installation", NO_PROOF, 403)

    @property
    def required(self) -> bool:
        # A browser install has no proxy. The live dashboard switch cannot open its service routes.
        return self._settings.companion_proof_required or getattr(self._settings, "_browser_owner", False) is True

    def holds(self, caller: Caller) -> bool:
        """Whether a stream opened by ``caller`` may send its next frame."""
        if not self.required:
            return True
        return caller.granted and (caller.device is None or caller.device.id not in self._revoked)

    async def end_streams(self, device: Device) -> None:
        """A revoke hook: the device's open streams end before their next frame."""
        self._revoked.add(device.id)

    def _without(self, request: Request, path: str, missing: str, body: dict[str, Any], status: int) -> Response | None:
        required = self.required
        key = ("refused" if required else "let through", request.method, path, missing, _client(request))
        now = self._clock()
        if now - self._logged.get(key, float("-inf")) >= LOG_INTERVAL_SECONDS:
            self._logged[key] = now
            logger.warning("companion proof: %s %s %s (%s; client %s)", *key)
        return _json(body, status) if required else None


# ---- the pairing desk -------------------------------------------------------------------------------------------


def _code_digest(code: str) -> bytes:
    return hashlib.sha256(code.encode("ascii")).digest()


@dataclass
class _Pairing:
    digest: bytes
    name: str | None
    expires_at: float
    misses: int = 0
    state: str = "open"  # open, used or closed_tries; an open one past expires_at reads as expired


class PairingDesk:
    """The one open pairing, in this process's memory only and as the digest of its code, and the redeem limit.

    ``take`` is synchronous on purpose: nothing awaits between "the code is open and matches" and "it is used", so two
    redeems of one code cannot both succeed."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._pairing: _Pairing | None = None
        self._redeems: list[float] = []
        # Compared against when no pairing is open, so every redeem does the same work. Random: nothing matches it.
        self._dummy = hashlib.sha256(secrets.token_bytes(32)).digest()

    def open(self, name: str | None, *, person: str | None = None) -> str:
        """Open a pairing (replacing any other) for a device the owner names ``name`` (None: the device's own name).
        Returns the code, ``XXXX-XXXX``, which is kept nowhere."""
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        self.person = person
        self._pairing = _Pairing(digest=_code_digest(code), name=name, expires_at=self._clock() + CODE_TTL_SECONDS)
        return f"{code[:4]}-{code[4:]}"

    def _prune(self) -> float:
        now = self._clock()
        self._redeems = [t for t in self._redeems if now - t < _REDEEM_WINDOW_SECONDS]
        return now

    def admit_redeem(self) -> int | None:
        """Take a slot of the redeem limit: None when the call may go on, else the seconds until a slot is free."""
        now = self._prune()
        if len(self._redeems) >= REDEEM_PER_MINUTE:
            return max(1, math.ceil(_REDEEM_WINDOW_SECONDS - (now - self._redeems[0])))
        self._redeems.append(now)
        return None

    def limited(self) -> bool:
        """Whether the redeem limit is full now."""
        self._prune()
        return len(self._redeems) >= REDEEM_PER_MINUTE

    def take(self, code: object) -> tuple[bool, str | None]:
        """``(True, the owner's name or None)`` when ``code`` is the open pairing's, which is then used; else
        ``(False, None)``. The code is normalised (upper case, whitespace and ``-`` removed), hashed and compared in
        constant time with the open pairing's digest, or with a dummy when none is open, so the work is the same
        whatever the outcome. A well-formed code that does not match is a miss, and the fifth miss closes the pairing;
        a malformed one (wrong length, a symbol outside the alphabet) is no miss."""
        text = code if isinstance(code, str) and len(code) <= _CODE_SCAN_CHARS else ""
        normalised = "".join(text.upper().split()).replace("-", "")
        well_formed = len(normalised) == CODE_LENGTH and all(char in CODE_ALPHABET for char in normalised)
        candidate = _code_digest(normalised if well_formed else "0" * CODE_LENGTH)
        pairing = self._pairing
        live = pairing is not None and pairing.state == "open" and self._clock() < pairing.expires_at
        matched = hmac.compare_digest(candidate, pairing.digest if live and pairing is not None else self._dummy)
        if not (live and well_formed) or pairing is None:
            return False, None
        if matched:
            pairing.state = "used"
            return True, pairing.name
        pairing.misses += 1
        if pairing.misses >= CODE_MAX_MISSES:
            pairing.state = "closed_tries"
            logger.warning("the open pairing code was closed after %d wrong tries", CODE_MAX_MISSES)
        return False, None

    def status(self) -> dict[str, Any] | None:
        """The pairing's state for the owner: None (none opened since the start); ``open`` with ``expires_in``
        (seconds) and ``tries_left``; ``used``; ``closed_tries``; ``expired``. Never the code or its digest."""
        pairing = self._pairing
        if pairing is None:
            return None
        if pairing.state != "open":
            return {"state": pairing.state}
        left = pairing.expires_at - self._clock()
        if left <= 0:
            return {"state": "expired"}
        return {"state": "open", "expires_in": math.ceil(left), "tries_left": CODE_MAX_MISSES - pairing.misses}


# ---- the request bodies -----------------------------------------------------------------------------------------


class _PairingBody(BaseModel):
    """``POST /a2ui/devices/pairings``: an optional name the owner gives the device."""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    name: StrictStr | None = None
    person: StrictStr | None = None


class _ChatBody(BaseModel):
    """PUT /a2ui/devices/{id}/chat: a real true or false, nothing else."""

    model_config = ConfigDict(extra="forbid")
    allowed: StrictBool


class _RedeemBody(BaseModel):
    """``POST /a2ui/devices/redeem``: the code, the device's push installation id and the name it reports."""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    code: StrictStr
    installation_id: Annotated[
        StrictStr, StringConstraints(strip_whitespace=True, min_length=1, max_length=INSTALLATION_ID_MAX_CHARS)
    ]
    name: Any = None  # any value: clean_name keeps what it can and ignores the rest

    @field_validator("installation_id")
    @classmethod
    def _printable(cls, value: str) -> str:
        """Refused here, before the code is taken, rather than by the insert after it: a control character, or text
        that is not valid UTF-8 (a lone surrogate)."""
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
            raise ValueError("installation_id has a control character")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("installation_id is not valid text") from None
        return value


# ---- the routes -------------------------------------------------------------------------------------------------


def _json(payload: dict[str, Any], status_code: int = 200, **kwargs: Any) -> JSONResponse:
    headers = {**NO_STORE, **kwargs.pop("headers", {})}
    return JSONResponse(payload, status_code=status_code, headers=headers, **kwargs)


async def _body(request: Request) -> Any:
    """The JSON body, ``{}`` when there is none; raises ValueError when it is not JSON."""
    raw = await request.body()
    if not raw.strip():
        return {}
    return json.loads(raw)


def build_device_routes(
    *,
    store: DeviceStore,
    desk: PairingDesk,
    guard: OwnerGuard,
    settings: Any,
    bus: Any = None,
    http: httpx.AsyncClient | None = None,
    on_chat_denied: RevokeHook | None = None,
) -> list[Route]:
    """The six device routes over ``store`` and ``desk``. The owner's four go behind ``guard``. ``bus`` may be a
    lazy component; ``http`` is the client the Telegram line is sent with (a new one per send when None).
    ``on_chat_denied(device)`` runs after the owner took a device's chat permission back (its waiting reads and
    running replies end); a failure of it is logged by its class and the permission stays taken back."""

    def safe(handler: Handler) -> Handler:
        async def run(request: Request) -> Response:
            try:
                return await handler(request)
            except Exception as exc:
                # The class only, never a traceback: a database error's text can carry a digest it was given.
                logger.warning("a companion device route failed: %s (%s)", handler.__name__, type(exc).__name__)
                return _json(UNPROCESSABLE, 500)

        run.__name__ = handler.__name__
        if handler in (redeem, unpair):  # Each checks its own one-use code or paired device token.
            run.pairing_guarded = True  # type: ignore[attr-defined]
        return run

    async def send_line(text: str) -> None:
        """One plain-text Telegram line to the owner, when Telegram is set up. Never raises."""
        token = getattr(settings, "telegram_bot_token", None)
        chat_id = getattr(settings, "telegram_chat_id", None)
        if not token or not chat_id:
            return
        client = http or httpx.AsyncClient()
        try:
            await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text},
                timeout=10,
            )
        except Exception as exc:
            logger.warning("a companion device line was not sent (%s)", type(exc).__name__)
        finally:
            if http is None:
                await client.aclose()

    async def notify_owner(device: Device) -> None:
        """One plain-text Telegram line naming the device, and the change event (the action and the device's id).
        Never fails the pairing."""
        if bus:
            try:
                data = {"action": "paired", "device_id": str(device.id)}  # no name: it is the caller's choice
                await bus.emit(Event(type=DEVICE_EVENT, agent_id=settings.agent_id, data=data))
            except Exception as exc:
                logger.warning("the companion device event was not emitted (%s)", type(exc).__name__)
        await send_line(
            f"Companion device paired: {device.name}. "
            "If you did not just do this, open Devices in the dashboard and revoke it."
        )

    async def open_pairing(request: Request) -> Response:
        """POST /a2ui/devices/pairings (owner): a new code, shown once."""
        try:
            body = _PairingBody.model_validate(await _body(request))
        except (ValueError, ValidationError):
            return _json({"error": "the body must be a JSON object with an optional string name"}, 400)
        name = None
        if body.name is not None and body.name.strip():
            name = clean_name(body.name)
            if name is None:
                return _json({"error": "the name has no letter or digit that can be shown"}, 400)
        if await store.live_count() >= MAX_LIVE_DEVICES:
            return _json(TOO_MANY_DEVICES, 409)
        person = clean_name(body.person)
        if body.person and body.person.strip() and not person:
            return _json({"error": "enter a printable name for this person"}, 400)
        return _json({
            "code": desk.open(name, person=person),
            "expires_in": CODE_TTL_SECONDS,
            **({"person": person} if person else {}),
        })

    async def list_devices(request: Request) -> Response:
        """GET /a2ui/devices (owner): the devices, the pairing's state and whether redeeming is limited now."""
        devices = await store.list_devices()
        chat = {"enabled": getattr(settings, "companion_chat_enabled", False) is True}
        redeem = {"limited": desk.limited()}
        return _json({"devices": devices, "pairing": desk.status(), "redeem": redeem, "chat": chat})

    async def revoke_device(request: Request) -> Response:
        """DELETE /a2ui/devices/{id} (owner)."""
        revoked = await store.revoke(request.path_params["id"])
        if revoked is None:
            return _json({"error": "no such device"}, 404)
        return _json({"revoked": revoked})

    async def set_chat(request: Request) -> Response:
        """PUT /a2ui/devices/{id}/chat (owner): allow or forbid the device to use the owner's chat."""
        try:
            body = _ChatBody.model_validate(await _body(request))
        except (ValueError, ValidationError):
            return _json({"error": "the body must be a JSON object with a true or false allowed"}, 400)
        device_id = request.path_params["id"]
        name = await store.set_chat_allowed(device_id, body.allowed)
        if name is None:
            return _json({"error": "no such device"}, 404)
        # Straight after the write: the waiting reads look the permission up again and end, and so do the replies.
        if not body.allowed and on_chat_denied is not None:
            try:
                await on_chat_denied(Device(id=uuid.UUID(str(device_id)), name="", installation_id=""))
            except Exception as exc:
                logger.warning("the chat permission hook failed (%s): the permission stays off", type(exc).__name__)
        # The device's id and the proof only: never a name or a token.
        verb = "allowed" if body.allowed else "forbidden"
        logger.info("companion device %s: chat %s by the %s", device_id, verb, guard.proof(request))
        line = (
            f"Chat with Nous switched on for companion device: {name}. "
            "If you did not just do this, open Devices in the dashboard and revoke it."
        )
        return _json(
            {"id": str(device_id), "chat_allowed": body.allowed},
            background=BackgroundTask(send_line, line) if body.allowed else None,
        )

    async def redeem(request: Request) -> Response:
        """POST /a2ui/devices/redeem (no secret: the code is the proof). Every refused code answers ``NOT_VALID``.

        The live-device limit is checked when a pairing is opened, and again with the insert: a device that would be
        the eleventh live one (another pairing was redeemed meanwhile) is refused with 409 "revoke a device first",
        and its code, already taken, is used up."""
        if not json_media_type(request.headers.get("content-type")):
            return _json({"error": "Content-Type must be application/json"}, 415)
        try:
            body = _RedeemBody.model_validate(await _body(request))
        except (ValueError, ValidationError):
            # A fixed text: a validation error's own text could repeat the code.
            return _json({"error": "the body must be a JSON object with a string code and installation_id"}, 400)
        wait = desk.admit_redeem()
        if wait is not None:
            return _json({"error": "too many tries: wait a minute"}, 429, headers={"Retry-After": str(wait)})
        matched, owner_name = desk.take(body.code)
        if not matched:
            return _json(NOT_VALID, 404)
        person = desk.person  # take both values before the first await can let a new pairing open
        name = owner_name or clean_name(body.name) or DEFAULT_NAME
        try:
            device, token = await store.create(name, body.installation_id)
        except DeviceLimitReached:
            return _json(TOO_MANY_DEVICES, 409)
        public = getattr(settings, "a2ui_public_base_url", "")
        payload = {
            "device_id": str(device.id),
            "name": device.name,
            "token": token,
            "public_base_url": public.strip() if isinstance(public, str) and public.strip() else None,
            **({"person": person} if person else {}),
        }
        return _json(payload, background=BackgroundTask(notify_owner, device))

    async def unpair(request: Request) -> Response:
        """POST /a2ui/devices/unpair: the calling device revokes itself, by its own token only. The owner's and the
        proxy's secrets resolve to no device and are refused here."""
        caller = await guard.resolve(request, COMPANION)
        if not caller.granted or caller.device is None:
            if caller.refusal == DEVICE_TOKEN_REJECTED:
                return _json(REJECTED, 403)
            return _json(FORBIDDEN, 403)
        await store.revoke(caller.device.id)
        return _json({"revoked": True})

    return [
        guard.route("/a2ui/devices/pairings", safe(open_pairing), methods=["POST"]),
        Route("/a2ui/devices/redeem", safe(redeem), methods=["POST"]),
        Route("/a2ui/devices/unpair", safe(unpair), methods=["POST"]),
        guard.route("/a2ui/devices/{id}", safe(revoke_device), methods=["DELETE"]),
        guard.route("/a2ui/devices/{id}/chat", safe(set_chat), methods=["PUT"]),
        guard.route("/a2ui/devices", safe(list_devices), methods=["GET"]),
    ]
