"""F092: SurfaceService — surface lifecycle, outbox, and live broadcast.

Authoritative state lives on ``nous_system.a2ui_surfaces`` (components +
data_model updated on every mutation); the outbox is a delta log for
connected SSE clients only. Reconnect is hydration-first on the client, so
replay correctness is an optimization, not a durability requirement.

Concurrency notes (review findings, do not simplify away):

- Broadcast happens strictly AFTER commit — a subscriber must never see an
  envelope whose row could still roll back.
- ``BIGSERIAL`` seq values become visible at commit, not insert, so a bare
  ``seq > watermark`` scan can permanently skip a row committed late. Every
  catch-up read therefore only advances over rows older than
  ``_LAG_WINDOW_SECONDS``.
- Subscriber queues are bounded and fed with ``put_nowait``; a slow consumer
  overflows, is dropped, and its stream tells the client to resync (F087
  precedent: drop-on-full by design, never backpressure a producer).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.exc import IntegrityError

from nous.a2ui.intention_keys import INTENTION_DEDUP_PREFIX as _INTENTION_PREFIX
from nous.dag.approval import DEDUP_PREFIX as _DAG_APPROVAL_PREFIX
from nous.storage.database import Database
from nous.storage.models import A2uiAction, A2uiOutbox, A2uiPage, A2uiSurface

from .actions import EXPIRED_UNANSWERED
from .builders.heartbeat_findings import fully_triaged
from .dsl import BuiltSurface, SurfaceValidationError
from .grammar import lint_micro_app
from .pages import PageClosed


class ReservedDedupKeyError(ValueError):
    """A push used a dedup-key prefix reserved for another producer.

    A ValueError, never a PermissionError: the DAG orchestrator reads a
    PermissionError from push_built as a censor refusal and fails the node
    for good (Harness Phase 3 §3.14).
    """


class _DedupRaceRetry(Exception):
    """Internal: a dedup match surfaced on the UNLOCKED push branch (two
    first-time producers raced). Raised out of the DB session so the
    connection is released, then push_built re-enters via the locked path
    (codex round 7)."""


class FallbackOverwriteRefused(Exception):
    """A degraded compose fallback would have replaced a healthy live app.

    Raised from INSIDE the per-surface dedup lock, in the same transaction
    that read the row it protects (codex P2): the guard's first shape was a
    read in its own session BEFORE push_built, which is a TOCTOU — the probe
    could see nothing (or a stub), another producer could publish a real app,
    and the fallback would then replace it. Deciding refusal where the
    replacement is decided makes the two one atomic step.
    """


# The markdown fallback renders exactly this many components (root, header,
# section, body, footer). A live app with more than this carries real
# authored content, so replacing it with a fallback is a net loss.
_FALLBACK_COMPONENT_COUNT = 5


def _card_triaged(data_model: Any) -> bool:
    """``fully_triaged`` on a stored data model, tolerating a non-dict row."""
    return isinstance(data_model, dict) and fully_triaged(data_model.get("findings"))


def _overwrite_refusal(existing: A2uiSurface, dedup_key: str | None) -> str | None:
    """Refusal message when a fallback push would destroy ``existing``.

    None means the push may proceed: the live app is itself a degraded
    fallback, which a retry can only improve.
    """
    spec = existing.app_spec or {}
    components = len(existing.components or [])
    archetype = str(spec.get("archetype") or "")
    if archetype == "fallback" and components <= _FALLBACK_COMPONENT_COUNT:
        return None
    hint = str(spec.get("update_hint") or "")
    return (
        "composition failed and the existing app was PRESERVED: "
        f"{dedup_key!r} is live with {components} components "
        f"(archetype {archetype or 'unknown'}), and the fallback render "
        "would have replaced it with a degraded stub. Nothing was "
        "published. Retry with a simpler intent or fewer sources"
        + (f", or update it in place: {hint}" if hint else "")
        + ". Do not report this action as successful."
    )


logger = logging.getLogger(__name__)

_LAG_WINDOW_SECONDS = 2
_SUBSCRIBER_QUEUE_SIZE = 256


class _LockEntry:
    """A per-surface lock plus the count of tasks holding or awaiting it."""

    __slots__ = ("lock", "refs")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.refs = 0


class SurfaceService:
    def __init__(
        self,
        database: Database,
        settings: Any,
        heart: Any = None,
        push: Any = None,
    ):
        self._db = database
        self._settings = settings
        self._heart = heart
        # F097: the FCM leg. None (or unconfigured) means the Telegram ping is
        # the only notification, which is exactly the pre-F097 behaviour.
        self._push = push
        self._subscribers: set[asyncio.Queue] = set()
        # Disposable status only. A process restart loses it, exactly like the worker running the tool.
        self._steps: dict[tuple[str, str], dict[str, str]] = {}
        self._cooling: set[tuple[str, str]] = set()
        self._changed: set[tuple[str, str]] = set()
        self._pending_tasks: set[asyncio.Task] = set()
        # Called with (session_id, surface_id, title, kind) after each push. A dedup retry re-enters push_built, so
        # one push can call a listener twice.
        self.push_listeners: list[Callable[[str | None, str, str, str], None]] = []
        self.page_listeners: list[Callable[[str, str, str], Awaitable[None]]] = []
        # Called after each deleteSurface: a card was closed, or is being replaced.
        self.close_listeners: list[Callable[[], None]] = []
        # Per-surface serialization shared by the ActionRouter AND the expiry
        # sweep (codex P1): an action could pass its live check and still be
        # mid-handler when the sweep claimed the surface, recording both a
        # completed action and a contradictory expired-unanswered row. One lock
        # registry means expiry waits for in-flight actions and vice versa.
        self.page_checks: dict[str, tuple[str, float, dict]] = {}
        self._surface_locks: dict[str, _LockEntry] = {}
        # F092.2: session_id -> monotonic deadline. app.close on a surface
        # with a running agent action cancels the subtask, but a mid-flight
        # worker is not preempted (SubtaskManager.cancel contract) — its
        # compose_surface would land AFTER the close, and dedup matches only
        # LIVE surfaces, so the completion would recreate the app the user
        # just closed. Blocking the cancelled subtask's own push session is
        # the precise guard: legitimate re-creates from chat are untouched.
        # In-process only (restart loses it) — same class as the action
        # watcher; the block's whole reason to exist dies with the worker.
        self._blocked_push_sessions: dict[str, float] = {}

    def block_push_session(self, session_id: str, ttl_seconds: float) -> None:
        """Refuse push_built from this session for ttl_seconds (F092.2)."""
        if not session_id:
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        # Prune on write (codex P2): an entry is otherwise removed only if
        # ITS exact session is checked after expiry — but a cancelled
        # queued action never pushes at all, so most entries would live
        # forever and the map grows unbounded in a long-lived process.
        # Bounded cost: the map holds one entry per recent retirement.
        expired = [sid for sid, dl in self._blocked_push_sessions.items() if now >= dl]
        for sid in expired:
            self._blocked_push_sessions.pop(sid, None)
        self._blocked_push_sessions[session_id] = now + ttl_seconds

    def _push_session_blocked(self, session_id: str | None) -> bool:
        if not session_id:
            return False
        deadline = self._blocked_push_sessions.get(session_id)
        if deadline is None:
            return False
        if asyncio.get_running_loop().time() >= deadline:
            self._blocked_push_sessions.pop(session_id, None)
            return False
        return True

    @asynccontextmanager
    async def surface_lock(self, surface_id: str) -> AsyncIterator[None]:
        """Serialize mutations of one surface (refcounted; see ActionRouter).

        The refcount mutations sit on either side of the await with no await
        between check and delete, so they are atomic under the event loop.
        """
        entry = self._surface_locks.setdefault(surface_id, _LockEntry())
        entry.refs += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.refs -= 1
            if entry.refs == 0 and self._surface_locks.get(surface_id) is entry:
                self._surface_locks.pop(surface_id, None)

    # ------------------------------------------------------------------ push

    async def push_built(
        self,
        built: BuiltSurface,
        *,
        dedup_key: str | None = None,
        session_id: str | None = None,
        notify: bool | None = None,
        refuse_fallback_overwrite: bool = False,
        notify_text: str | None = None,
        reserved_key_ok: bool = False,
        telegram_ping: bool | None = None,
        pre_broadcast: Callable[[], None] | None = None,
        pre_broadcast_rollback: Callable[[], None] | None = None,
        _dedup_retry: bool = False,
        _race_retries: int = 0,
    ) -> str:
        """Persist a built surface and broadcast it. Returns the surface_id.

        With a ``dedup_key`` matching a live surface, the existing surface is
        updated in place (components + data model replaced) instead of a new
        card being created — a hourly heartbeat check must not stack 24 cards.
        Two producers racing the same key are serialized by the partial
        UNIQUE index on (agent_id, dedup_key) WHERE live (codex P2): the
        loser's insert raises and retries once down the update path.

        ``telegram_ping``: ``None`` keeps the ``a2ui_telegram_notify_enabled``
        rule (``_telegram_ping_wanted``); ``False`` never sends the
        ``[companion]`` ping; ``True`` always does (no production caller passes
        True). The FCM alert is unaffected. Only the owner's intention cards
        pass ``False``: their Telegram message is the publisher's own.

        ``refuse_fallback_overwrite`` marks this push as a DEGRADED render:
        if it would replace a healthy live app it raises
        :class:`FallbackOverwriteRefused` instead, evaluated under the same
        per-surface lock as the replacement it protects.
        """
        reserved = ("goal-draft:", "goal-resume:", "between:", "page:", "page-ask:", "night-question:")
        if dedup_key and dedup_key.startswith(reserved) and not reserved_key_ok:
            raise ReservedDedupKeyError("This key is reserved for owner drafts")
        if dedup_key and dedup_key.startswith(_DAG_APPROVAL_PREFIX) and not reserved_key_ok:
            # Harness Phase 3 §3.14: a push under this prefix would replace a
            # DAG approval card's text in place — same id, taps still answer
            # the node. Only the orchestrator may use it.
            raise ReservedDedupKeyError(
                f"dedup_key prefix {_DAG_APPROVAL_PREFIX!r} is reserved for DAG approval cards"
            )
        if dedup_key and dedup_key.startswith(_INTENTION_PREFIX) and not reserved_key_ok:
            # F099 Phase 3a: the owner's proposal and question cards. A push under this prefix would replace a
            # card's text in place (same id, taps still answer its row) or mint a card whose buttons call an owner
            # action. Only the continuation's publisher may use it.
            raise ReservedDedupKeyError(
                f"dedup_key prefix {_INTENTION_PREFIX!r} is reserved for the owner's intention cards"
            )
        if self._push_session_blocked(session_id):
            # F092.2: this session belongs to a cancelled agent-action
            # subtask whose app the user closed mid-action — its completion
            # push would recreate the closed app (dedup matches live only).
            raise PermissionError(
                "the app this action belonged to was closed by the user — "
                "do not recreate it; end the task without pushing"
            )
        built.validate()
        if built.kind == "page" and built.page is None:
            raise ValueError("A page must be published with its document")
        if built.page is not None:
            prefix = {"page": "page:", "approval_gate": "page-ask:"}.get(built.kind)
            if not (reserved_key_ok and prefix and dedup_key and dedup_key.startswith(prefix)):
                raise ValueError("Only the page publisher can attach a document")
        if built.kind == "micro_app":
            # F092.1 fail-closed at creation, deliberately a fixed subset
            # check rather than a handler-metadata predicate: the action
            # registry grew 8 → 11 verbs in one PR, and a subset against
            # a fixed set cannot drift with it. F092.2 widens the set to
            # app.act ONLY when the flag is on AND app_spec actually
            # declares agent_actions — allowed_actions is server-built in
            # compose(), so this guard is a backstop, not the gate.
            allowed = {"app.close"}
            if getattr(self._settings, "a2ui_agent_actions_enabled", False) and (
                built.app_spec or {}
            ).get("agent_actions"):
                allowed.add("app.act")
            forbidden = set(built.allowed_actions) - allowed
            if forbidden:
                raise ValueError(
                    f"micro-app surfaces may only offer {sorted(allowed)}, got {sorted(forbidden)}"
                )
            if built.priority > 1:
                raise ValueError("micro-apps are never blocking: priority must be 0 or 1")
            lint = lint_micro_app(
                built.components, archetype=(built.app_spec or {}).get("archetype")
            )
            if lint:
                raise SurfaceValidationError(lint)
        # The page publisher checks all text and only embeds visible prose before the trial.
        if built.page is None:
            await self._censor_gate(built)

        agent_id = self._settings.agent_id
        now = datetime.now(UTC)
        expires_at = (now + built.expires_in) if built.expires_in else None

        # A dedup REPLACEMENT must serialize with in-flight actions on the
        # existing surface (codex P1): without the lock, an action validated
        # against the old components could patch or resolve the freshly
        # committed replacement. Resolve the target id first, then re-run the
        # lookup INSIDE the same per-surface lock the ActionRouter holds.
        surface_id: str | None = None
        if dedup_key:
            async with self._db.session() as session:
                existing_id = (
                    await session.execute(
                        select(A2uiSurface.surface_id).where(
                            A2uiSurface.agent_id == agent_id,
                            A2uiSurface.dedup_key == dedup_key,
                            A2uiSurface.status == "live",
                        )
                    )
                ).scalar_one_or_none()
            if existing_id is not None:
                async with self.surface_lock(existing_id):
                    surface_id = await self._push_transaction(
                        built,
                        dedup_key=dedup_key,
                        session_id=session_id,
                        notify=notify,
                        _dedup_retry=_dedup_retry,
                        agent_id=agent_id,
                        now=now,
                        expires_at=expires_at,
                        refuse_fallback_overwrite=refuse_fallback_overwrite,
                        notify_text=notify_text,
                        reserved_key_ok=reserved_key_ok,
                        telegram_ping=telegram_ping,
                        pre_broadcast=pre_broadcast,
                        pre_broadcast_rollback=pre_broadcast_rollback,
                        _race_retries=_race_retries,
                        _locked_surface_id=existing_id,
                    )
        if surface_id is None:
            surface_id = await self._push_transaction(
                built,
                dedup_key=dedup_key,
                session_id=session_id,
                notify=notify,
                _dedup_retry=_dedup_retry,
                agent_id=agent_id,
                now=now,
                expires_at=expires_at,
                refuse_fallback_overwrite=refuse_fallback_overwrite,
                notify_text=notify_text,
                reserved_key_ok=reserved_key_ok,
                telegram_ping=telegram_ping,
                pre_broadcast=pre_broadcast,
                pre_broadcast_rollback=pre_broadcast_rollback,
                _race_retries=_race_retries,
            )
        # Before the cap: the card is there now, whatever happens to the others.
        if built.replaces_approval:
            # The session may be answering a different question by now.
            for replace in self.page_listeners:
                try:
                    await replace(built.replaces_approval, surface_id, built.title)
                except Exception as exc:
                    logger.warning("approved page could not replace its chat card (%s)", type(exc).__name__)
        else:
            for listener in self.push_listeners:
                try:
                    listener(session_id, surface_id, built.title, built.kind)
                except Exception as exc:
                    logger.warning("a push listener failed (%s)", type(exc).__name__)
        if built.kind in ("micro_app", "page"):
            # Cap enforcement is POST-insert reconciliation (codex round 9):
            # a pre-insert check is a TOCTOU — two concurrent pushes both
            # count against the same snapshot, both admit, and the cap is
            # exceeded with no correction until the next push. Reconciling
            # after the row exists is self-correcting under concurrency:
            # every pusher evicts down to the cap by the same deterministic
            # LRU ordering, eviction is idempotent under the per-victim
            # lock, and the just-pushed app carries the newest updated_at
            # so the ordering protects it by construction. Runs OUTSIDE the
            # dedup lock: victims take their own locks, and nesting them
            # under another surface's lock is an ordering hazard.
            await self._reconcile_cap(built.kind)
        return surface_id

    async def _push_transaction(
        self,
        built: BuiltSurface,
        *,
        dedup_key: str | None,
        session_id: str | None,
        notify: bool | None,
        _dedup_retry: bool,
        refuse_fallback_overwrite: bool = False,
        notify_text: str | None = None,
        reserved_key_ok: bool = False,
        telegram_ping: bool | None = None,
        pre_broadcast: Callable[[], None] | None = None,
        pre_broadcast_rollback: Callable[[], None] | None = None,
        agent_id: str,
        now: datetime,
        expires_at: datetime | None,
        _race_retries: int = 0,
        _locked_surface_id: str | None = None,
    ) -> str:
        try:
            return await self._push_transaction_inner(
                built,
                dedup_key=dedup_key,
                session_id=session_id,
                notify=notify,
                _dedup_retry=_dedup_retry,
                refuse_fallback_overwrite=refuse_fallback_overwrite,
                notify_text=notify_text,
                reserved_key_ok=reserved_key_ok,
                telegram_ping=telegram_ping,
                pre_broadcast=pre_broadcast,
                pre_broadcast_rollback=pre_broadcast_rollback,
                agent_id=agent_id,
                now=now,
                expires_at=expires_at,
                _locked_surface_id=_locked_surface_id,
            )
        except _DedupRaceRetry:
            # Session is closed by now; the recursion re-runs the
            # preliminary lookup, finds the CURRENT race winner, and locks
            # THAT row. Bounded (codex round 8): pathological dedup churn
            # (close + recreate between every lookup) must terminate as an
            # error, not recurse forever.
            if _race_retries >= 3:
                raise RuntimeError(
                    f"dedup race on {dedup_key!r} did not settle after 3 retries"
                ) from None
            return await self.push_built(
                built,
                dedup_key=dedup_key,
                session_id=session_id,
                notify=notify,
                refuse_fallback_overwrite=refuse_fallback_overwrite,
                notify_text=notify_text,
                reserved_key_ok=reserved_key_ok,
                telegram_ping=telegram_ping,
                pre_broadcast=pre_broadcast,
                pre_broadcast_rollback=pre_broadcast_rollback,
                _dedup_retry=_dedup_retry,
                _race_retries=_race_retries + 1,
            )

    async def _push_transaction_inner(
        self,
        built: BuiltSurface,
        *,
        dedup_key: str | None,
        session_id: str | None,
        notify: bool | None,
        _dedup_retry: bool,
        refuse_fallback_overwrite: bool = False,
        notify_text: str | None = None,
        reserved_key_ok: bool = False,
        telegram_ping: bool | None = None,
        pre_broadcast: Callable[[], None] | None = None,
        pre_broadcast_rollback: Callable[[], None] | None = None,
        agent_id: str,
        now: datetime,
        expires_at: datetime | None,
        _locked_surface_id: str | None = None,
    ) -> str:
        # F092.2 re-check (codex P1): the entry check in push_built runs
        # before any lock wait or DB work, so a cancelled action's push
        # could pass it, wait out the dedup lock while app.close blocked
        # the session and resolved the surface, and then land here with no
        # live dedup match — inserting a fresh surface and recreating the
        # app the user closed. Re-checking after the lock wait, immediately
        # before the transaction, closes both named interleavings
        # (block-during-lock-wait and block-between-check-and-lookup).
        if self._push_session_blocked(session_id):
            raise PermissionError(
                "the app this action belonged to was closed by the user — "
                "do not recreate it; end the task without pushing"
            )
        async with self._db.session() as session:
            existing = None
            if dedup_key:
                existing = (
                    await session.execute(
                        select(A2uiSurface).where(
                            A2uiSurface.agent_id == agent_id,
                            A2uiSurface.dedup_key == dedup_key,
                            A2uiSurface.status == "live",
                        )
                    )
                ).scalar_one_or_none()

            if existing is not None and existing.surface_id != _locked_surface_id:
                # Late dedup match on the UNLOCKED branch (codex round 7):
                # two first-time producers raced, the loser's preliminary
                # lookup saw no row, and this inner lookup now does. A
                # replacement here would commit WITHOUT the per-surface
                # lock — sliding under an in-flight refine/refresh that
                # already passed its epoch check. Raise out of the session
                # (so the connection is RELEASED before any lock wait —
                # waiting on the lock while holding a pool connection could
                # starve the very lock holder) and re-enter through
                # push_built's locked path.
                raise _DedupRaceRetry

            if built.page is not None:
                if not self._settings.a2ui_page_cards_enabled:
                    raise ValueError("Pages are disabled")
                if len(built.page.html.encode()) > self._settings.a2ui_page_max_bytes:
                    raise ValueError("Page exceeds the current size limit")
                if existing is not None and (existing.kind != "page" or built.kind != "page"):
                    raise ValueError("This page is already awaiting approval")
                version = existing.components[0]["version"] + 1 if existing else 1
                if built.page.previous and (existing is None or existing.surface_id != built.page.previous):
                    raise PageClosed("This page was closed.")
                # Serialize a new replacement question with closing the original.
                if built.kind == "approval_gate":
                    previous = built.app_spec["page_request"].get("previous")
                    if previous and not await session.scalar(
                        select(A2uiSurface.surface_id)
                        .where(
                            A2uiSurface.agent_id == agent_id,
                            A2uiSurface.surface_id == previous,
                            A2uiSurface.status == "live",
                        )
                        .with_for_update()
                    ):
                        raise PageClosed("This page was closed.")
                if version != built.page.version:
                    raise ValueError("The page changed during publishing. Try again.")
                if built.kind == "page" and built.components[0]["version"] != version:
                    raise ValueError("Wrong page version")
            if existing is not None:
                if refuse_fallback_overwrite:
                    # F092.3 (codex P2): evaluated HERE — same lock, same
                    # transaction, same row that is about to be overwritten
                    # — so no producer can slip a healthy app in between the
                    # check and the replacement.
                    refusal = _overwrite_refusal(existing, dedup_key)
                    if refusal is not None:
                        raise FallbackOverwriteRefused(refusal)
                surface_id = existing.surface_id
                # Captured BEFORE data_model is overwritten: the pending
                # stamp identifies the action subtask whose recompose this
                # push may be (see the origin rule below).
                _old_pending = ((existing.data_model or {}).get("meta") or {}).get(
                    "pendingAction"
                )
                existing.components = built.components
                existing.data_model = built.data_model
                existing.title = built.title
                existing.priority = built.priority
                existing.allowed_actions = built.allowed_actions
                # Provenance must follow the content (codex P2): a reused
                # dedup_key describing a NEW occurrence carries a new
                # trace_id — leaving the old one would misdirect
                # course-corrections at the stale decision.
                existing.trace_id = built.trace_id
                existing.app_spec = built.app_spec
                # Origin follows the replacement (codex round 4): a scheduled
                # compose replacing a chat-origin app via the shared dedup
                # key must read origin="agent" in live_index and the Phase 5
                # measurement — the row column is authoritative (the origin
                # embedded in the surface_id is only its minting label).
                # ONE exception (F092.2, codex P2): the action subtask's own
                # recompose runs is_background → origin "agent", but it is a
                # USER-triggered update of this very app — letting it flip a
                # chat-origin pull app to "agent" would reclassify pull as
                # push in the measurement. Recognized by the pushing session
                # matching the pending stamp's subtask_id.
                if not self._is_own_action_push(_old_pending, session_id):
                    existing.origin = built.origin
                if session_id is not None:
                    existing.session_id = session_id
                # Fresh clock, NOT the `now` captured in push_built (codex
                # round 10): this write can sit behind the surface lock for
                # seconds waiting out a refine, and stamping the pre-wait
                # time would move updated_at BACKWARDS past that mutation —
                # making the just-replaced app the LRU eviction victim.
                existing.updated_at = datetime.now(UTC)
                existing.expires_at = expires_at
                # Every replacement ROTATES the nonce (codex P1): a stale
                # client holding the old card could otherwise submit an old
                # click that is accepted against the NEW occurrence (option
                # ids like 'approve' recur across occurrences). Rotation
                # forces the stale action to NONCE_MISMATCH. The new nonce +
                # priority travel in createSurface metadata, so replacement
                # is always delivered as deleteSurface + createSurface.
                existing.nonce = secrets.token_urlsafe(16)
                envelopes = [
                    {"version": "v1.0", "deleteSurface": {"surfaceId": surface_id}},
                    self._create_envelope(
                        surface_id,
                        built.catalog_id,
                        built.components,
                        built.data_model,
                        existing.nonce,
                        built.priority,
                        (built.app_spec or {}).get("theme"),
                        built.title,
                    ),
                ]
                created = False
            else:
                surface_id = f"nous:{built.origin}:{built.kind}:{uuid.uuid4().hex[:6]}"
                nonce = secrets.token_urlsafe(16)
                # F097: the push INTENT flag is written HERE, in the surface's
                # own INSERT, not after FCM accepts. Stamping on acceptance
                # would leave a permanent notification on any card resolved
                # during the send, and the DAG approval path closes cards
                # within milliseconds. Written once and never updated, so
                # `updated_at` — which drives epoch checks and cap eviction —
                # is untouched, and there is no window in which a fast resolve
                # reads NULL and skips the dismiss.
                will_push = self._push_intended(built, notify)
                session.add(
                    A2uiSurface(
                        surface_id=surface_id,
                        push_notified_at=now if will_push else None,
                        agent_id=agent_id,
                        origin=built.origin,
                        kind=built.kind,
                        catalog_id=built.catalog_id,
                        status="live",
                        priority=built.priority,
                        title=built.title,
                        components=built.components,
                        data_model=built.data_model,
                        allowed_actions=built.allowed_actions,
                        dedup_key=dedup_key,
                        nonce=nonce,
                        session_id=session_id,
                        trace_id=built.trace_id,
                        app_spec=built.app_spec,
                        expires_at=expires_at,
                    )
                )
                envelopes = [
                    self._create_envelope(
                        surface_id,
                        built.catalog_id,
                        built.components,
                        built.data_model,
                        nonce,
                        built.priority,
                        (built.app_spec or {}).get("theme"),
                        built.title,
                    )
                ]
                created = True

            # Explicit flush so the surface row exists before the outbox FK
            # references it — unit-of-work ordering alone proved unreliable
            # here (observed FK violation with add() + add_all() unflushed).
            try:
                await session.flush()
                if built.page is not None:
                    await built.page.save(session, agent_id, surface_id)
                rows = [A2uiOutbox(agent_id=agent_id, surface_id=surface_id, envelope=env) for env in envelopes]
                session.add_all(rows)
                # Second flush allocates outbox seq values (BIGSERIAL/RETURNING)
                # before commit, so pre_broadcast can run inside the transaction
                # and seqs are captured atomically with the commit.
                await session.flush()
                seqs = [row.seq for row in rows]
                # pre_broadcast runs inside the open transaction: if it raises,
                # the session __aexit__ rolls back and the surface is never
                # committed — a failed ingest fails the push rather than leaving
                # a live card with dead buttons (P2-1). On success, commit and
                # broadcast follow immediately so clients never see the surface
                # before its fingerprints are registered in the finding store.
                #
                # The hook mutates an IN-MEMORY store, which the DB transaction
                # cannot roll back: a commit that fails after the hook ran (
                # disconnect, serialization failure, deferred constraint) would
                # otherwise orphan the registration and expose it via
                # GET /heartbeat/findings for a surface that was never
                # published (codex round 3). Running the hook AFTER commit is
                # not a fix either — it just moves the window to "committed and
                # broadcast with dead buttons". So: hook before commit, and
                # compensate explicitly if the commit fails.
                ran_pre_broadcast = False
                if pre_broadcast is not None:
                    pre_broadcast()
                    ran_pre_broadcast = True
                try:
                    await session.commit()
                except BaseException:
                    if ran_pre_broadcast and pre_broadcast_rollback is not None:
                        try:
                            pre_broadcast_rollback()
                        except Exception:  # pragma: no cover - defensive
                            logger.exception(
                                "pre_broadcast_rollback failed after commit error"
                            )
                    raise
            except IntegrityError:
                # Lost the dedup race: another producer inserted the same
                # live (agent_id, dedup_key) first. Retry once — the lookup
                # now finds the winner and takes the update-in-place path.
                await session.rollback()
                if _dedup_retry or not dedup_key:
                    raise
                return await self.push_built(
                    built,
                    dedup_key=dedup_key,
                    session_id=session_id,
                    notify=notify,
                    # F092.3 (codex P1): the flag MUST survive this hop.
                    # This is precisely the race the guard exists for — a
                    # fallback and a healthy compose both saw no row, the
                    # healthy one won the insert, and the retry now takes
                    # the update-in-place path against it. Dropping the
                    # flag here would let the degraded render overwrite the
                    # app that just got published.
                    refuse_fallback_overwrite=refuse_fallback_overwrite,
                    notify_text=notify_text,
                    reserved_key_ok=reserved_key_ok,
                    telegram_ping=telegram_ping,
                    pre_broadcast=pre_broadcast,
                    pre_broadcast_rollback=pre_broadcast_rollback,
                    _dedup_retry=True,
                )

        for seq, env in zip(seqs, envelopes):
            self._broadcast(seq, env)

        should_notify = built.priority >= 1 if notify is None else notify
        if created and should_notify:
            wanted = self._telegram_ping_wanted(built, notify) if telegram_ping is None else telegram_ping
            if wanted:
                self._schedule_bg(self._notify_telegram(built.title, surface_id, text=notify_text))
            # F097: the same condition that stamped push_notified_at above.
            # `_push_intended` is the single definition both read, so the flag
            # can never disagree with whether a push was actually attempted.
            if self._push_intended(built, notify):
                # The setting alone left the Telegram message out (not the caller): it is sent when the phone
                # accepted nothing, once, after the push round and its second try.
                self._schedule_bg(
                    self._push_card(
                        surface_id,
                        built,
                        expires_at,
                        notify_text,
                        telegram_if_none=telegram_ping is None and not wanted,
                    )
                )
        return surface_id

    async def _push_card(
        self,
        surface_id: str,
        built: BuiltSurface,
        expires_at: datetime | None,
        notify_text: str | None,
        *,
        telegram_if_none: bool,
    ) -> None:
        """Send a new card's phone alert; with ``telegram_if_none``, its Telegram message when no phone accepted it.
        Neither a second try nor the Telegram message is sent for a card that was closed meanwhile."""
        # Both send rounds, plus 25 s for the wait between them and the sign-in, which alone can take minutes.
        limit = 2 * self._settings.a2ui_push_timeout_seconds + 25
        try:
            async with asyncio.timeout(limit):
                accepted = await self._push.notify_surface(
                    surface_id,
                    title=built.title,
                    body=notify_text or "",
                    priority=built.priority,
                    kind=built.kind,
                    expires_at=expires_at,
                    still_open=lambda: self._still_open(surface_id),
                )
        except Exception:
            logger.warning("F097 push round failed for %s", surface_id, exc_info=True)
            accepted = 0
        if telegram_if_none and accepted == 0 and await self._still_open(surface_id):
            await self._notify_telegram(built.title, surface_id, text=notify_text)

    async def _still_open(self, surface_id: str) -> bool:
        """Whether the card is still open. Yes when that cannot be read, so a card is never left without its alert."""
        try:
            async with self._db.session() as session:
                surface = await self._get_own(session, surface_id)
                return surface is not None and surface.status == "live"
        except Exception as exc:
            logger.warning("F097: the state of %s could not be read (%s)", surface_id, type(exc).__name__)
            return True

    def _push_intended(self, built: BuiltSurface, notify: bool | None) -> bool:
        """Would a newly created `built` be pushed to a phone?

        ONE definition, read both by the INSERT that stamps `push_notified_at`
        and by the post-commit send. If these two ever diverge, either a card
        is stamped and never pushed (a dismiss for nothing — harmless) or
        pushed and never stamped (a notification that can never be cancelled
        — not harmless), so they are not allowed to diverge.
        """
        if self._push is None or not getattr(self._push, "configured", False):
            return False
        return built.priority >= 1 if notify is None else bool(notify)

    def _telegram_ping_wanted(self, built: BuiltSurface, notify: bool | None) -> bool:
        """Should a notifying card also ping Telegram?

        Always, unless `a2ui_telegram_notify_enabled` is off. Then the message
        is sent at once only for a card the push leg would not carry; for a
        pushed card `_push_card` sends it when no phone accepted the push.
        """
        if getattr(self._settings, "a2ui_telegram_notify_enabled", True):
            return True
        return not self._push_intended(built, notify)

    def _schedule_dismiss(self, surface_ids: Iterable[str]) -> None:
        """Cancel the phone notifications for surfaces that just went terminal.

        Only for rows whose `push_notified_at` is set: a dismiss for a card
        that was never pushed is harmless but pointless, and the flag is the
        only record of which those were.
        """
        if self._push is None or not getattr(self._push, "configured", False):
            return
        for surface_id in surface_ids:
            self._schedule_bg(self._push.notify_dismiss(surface_id))

    def _create_envelope(
        self,
        surface_id: str,
        catalog_id: str,
        components: list[dict],
        data_model: dict,
        nonce: str,
        priority: int,
        theme: str | None = None,
        title: str | None = None,
    ) -> dict:
        extensions: dict[str, Any] = {
            "com_nous_nonce": nonce,
            "com_nous_priority": priority,
        }
        # F093 §3.2 — theme travels in createSurface metadata (like priority)
        # so the client can stamp data-theme on the app root. Only emitted
        # when set; absent ⇒ the renderer's nous-default.
        if theme:
            extensions["com_nous_theme"] = theme
        # The switcher chip for a micro_app is otherwise derived from the id's
        # kind segment, which is the constant "micro_app" for EVERY composed
        # app — so N live apps render as N chips all reading "app". The title
        # rides along the same way theme does; the client shortens it. Sent
        # for every kind (cheap, and the template chips keep their curated
        # KIND_LABELS regardless).
        if title:
            extensions["com_nous_title"] = title
        return {
            "version": "v1.0",
            "createSurface": {
                "surfaceId": surface_id,
                "catalogId": catalog_id,
                "sendDataModel": True,
                "metadata": {"extensions": extensions},
                "components": components,
                "dataModel": data_model,
            },
        }

    async def _censor_gate(self, built: BuiltSurface) -> None:
        """Push-time censor check on ALL the surface's prose.

        Title + data model + component literals (codex P1: heartbeat finding
        messages live as Text component literals, not data-model values, so
        a data-model-only flatten never showed them to the censors). Action
        names stay opaque tokens; the risky text a censor was written
        against is what gets matched. abort/refuse block the push; steer
        passes (guidance belongs to the agent's turn, not the surface).
        """
        await self.censor_built(built, where="push")

    async def censor_built(self, built: BuiltSurface, *, where: str = "push") -> None:
        """The push gate, callable by other writers of surface prose.

        F092.1 app.refine recomposes a surface's whole content and delivers
        it via update_components/update_data, which are transport, not
        policy — an app censored on the initial push must not be uncensored
        on every refine after (rev-arch P1). Raises PermissionError on a
        blocking match.
        """
        if self._heart is None:
            return
        prose = built.title + " " + _flatten_strings(built.data_model) + " " + _flatten_strings(built.components)
        blocking = await check_censors_chunked(self._heart, prose, where=where)
        if blocking is not None:
            raise PermissionError(f"surface blocked by censor: {blocking}")

    async def censor_prose(self, text_in: str, *, where: str) -> str | None:
        """Censor arbitrary prose headed for a live surface (app.refresh's
        re-fetched source data). Returns the blocking reason or None."""
        if self._heart is None:
            return None
        return await check_censors_chunked(self._heart, text_in, where=where)

    # ------------------------------------------------------------- mutations

    async def _get_own(self, session: Any, surface_id: str) -> A2uiSurface | None:
        """Agent-scoped surface lookup.

        Every read must carry the agent filter (codex P1): a bare primary-key
        get would let one agent's surface id disclose another agent's
        components, data model, and action nonce.
        """
        return (
            await session.execute(
                select(A2uiSurface).where(
                    A2uiSurface.surface_id == surface_id,
                    A2uiSurface.agent_id == self._settings.agent_id,
                )
            )
        ).scalar_one_or_none()

    async def update_data(self, surface_id: str, path: str | None, value: Any) -> int:
        """Patch the data model (authoritative row + outbox + broadcast).

        Returns the envelope's outbox seq. F092.4: a caller that answers an
        HTTP call (app.refresh / app.refine) reports the seq of its LAST
        envelope as the call's completion revision — the client holds its
        activity indicator until the stream delivers that seq or a snapshot's
        ``X-A2UI-Upto-Seq`` watermark covers it. Nothing weaker identifies the
        arrival: ``composedAt`` is second-precision, and a reconnect snapshot
        carries the refreshed data while suppressing the envelope.
        """
        async with self._db.session() as session:
            surface = await self._get_own(session, surface_id)
            if surface is None or surface.status != "live":
                raise KeyError(surface_id)
            # Deep copy, not dict(): a shallow copy shares its nested objects
            # with SQLAlchemy's committed-state snapshot, so an in-place
            # _pointer_set mutates BOTH. The flush then compares new == old,
            # finds them equal, and emits no UPDATE — the outbox envelope
            # still ships, so live clients update while the authoritative row
            # silently keeps the stale value. Top-level paths happened to
            # work; every nested path (all heartbeat.* patches) was lost.
            model = deepcopy(surface.data_model)
            if path in (None, "", "/"):
                if not isinstance(value, dict):
                    raise ValueError("whole-model replace requires an object")
                model = value
            else:
                _pointer_set(model, path, value)
            surface.data_model = model
            surface.updated_at = datetime.now(UTC)
            body: dict[str, Any] = {"surfaceId": surface_id, "value": value}
            if path not in (None, "", "/"):
                body["path"] = path
            envelope = {"version": "v1.0", "updateDataModel": body}
            row = A2uiOutbox(agent_id=surface.agent_id, surface_id=surface_id, envelope=envelope)
            session.add(row)
            await session.commit()
            seq = row.seq
        self._broadcast(seq, envelope)
        return seq

    async def update_components(
        self, surface_id: str, components: list[dict], *, app_spec: dict | None = None
    ) -> None:
        """Replace the component tree of a live surface (F092.1 app.refine).

        Delivered as ONE updateComponents envelope carrying the full new
        list — deliberately not a dedup re-push, which would tear down and
        recreate the surface (two envelopes, a repaint between them, a feed
        reorder, and a nonce rotation that races the client's next call).
        The store merges by component id and never deletes, so components
        the new tree no longer references linger client-side as invisible
        orphans until the next reconnect rebuilds from snapshot — accepted,
        bounded, and cheaper than mirroring the validator's reachability
        walk in a client GC (rev-ui #3).
        """
        async with self._db.session() as session:
            surface = await self._get_own(session, surface_id)
            if surface is None or surface.status != "live":
                raise KeyError(surface_id)
            if surface.kind == "page" or any(c.get("component") == "PageFrame" for c in components):
                raise ValueError("Publish a new page version to change a PageFrame")
            if surface.kind == "micro_app":
                # Same fail-closed grammar as push_built: a recomposition is
                # a creation as far as the renderer is concerned. (The
                # composer lints its own output; this guards future callers.)
                # Archetype for caps comes from the incoming app_spec if the
                # refine supplied one, else the surface's stored spec.
                spec = app_spec if app_spec is not None else (surface.app_spec or {})
                lint = lint_micro_app(components, archetype=spec.get("archetype"))
                if lint:
                    raise SurfaceValidationError(lint)
            surface.components = deepcopy(components)
            if app_spec is not None:
                # A refine recomposition carries a fresh spec (new refine
                # options, new provenance) — the row must follow or the next
                # refine validates against a stale allowlist.
                surface.app_spec = app_spec
            surface.updated_at = datetime.now(UTC)
            envelope = {
                "version": "v1.0",
                "updateComponents": {"surfaceId": surface_id, "components": components},
            }
            row = A2uiOutbox(agent_id=surface.agent_id, surface_id=surface_id, envelope=envelope)
            session.add(row)
            await session.commit()
            seq = row.seq
        self._broadcast(seq, envelope)

    async def _reconcile_cap(self, kind: str = "micro_app") -> None:
        """F092.1 §6.3: concurrency cap, not a TTL — enforced by POST-push
        reconciliation down to the cap. Touch = updated_at (refresh/refine/
        patch bump it) — the server never learns about views, so recency-of-
        use is the honest proxy, and the just-pushed app is the newest so
        it is never its own victim. Dedup replacements don't grow the count
        and reconcile to a no-op."""
        agent_id = self._settings.agent_id
        cap = self._settings.a2ui_max_live_pages if kind == "page" else self._settings.a2ui_max_live_apps

        def over_cap():
            # Successful unchanged page checks don't write the row. Include their
            # recency only for eviction, leaving feed order and outbox untouched.
            recent = A2uiSurface.updated_at
            if kind == "page" and self.page_checks:
                checks = {
                    sid: datetime.fromisoformat(answer["checkedAt"]) for sid, (_, _, answer) in self.page_checks.items()
                }
                recent = func.greatest(recent, case(checks, value=A2uiSurface.surface_id))
            return (
                select(A2uiSurface.surface_id, A2uiSurface.title)
                .where(A2uiSurface.agent_id == agent_id, A2uiSurface.kind == kind, A2uiSurface.status == "live")
                .order_by(recent.desc(), A2uiSurface.surface_id.desc())
                .offset(cap)
            )

        async with self._db.session() as session:
            victims = (await session.execute(over_cap())).all()
        for surface_id, title in victims:
            # Same discipline as the expiry sweep: the victim's surface lock
            # serializes eviction against an in-flight action/refine on it.
            async with self.surface_lock(surface_id):
                # Re-validate MEMBERSHIP under the lock (codex round 10): a
                # refine/refresh may have touched this victim between the
                # selection query and lock acquisition (no longer the LRU),
                # or a concurrent reconciler may already have evicted enough.
                # Evicting on the stale ranking would delete an actively
                # used app — under-eviction is fine (the next push
                # reconciles again), over-eviction is data the user watched
                # disappear. Tiebreak mirrors the selection ordering.
                async with self._db.session() as session:
                    remaining = over_cap().subquery()
                    check = select(remaining.c.surface_id).where(remaining.c.surface_id == surface_id)
                    if not await session.scalar(check):
                        continue
                logger.info("Evicting %s %s over cap %d", kind, surface_id, cap)
                try:
                    await self.resolve(surface_id, status="expired")
                except KeyError:
                    pass

    async def resolve(self, surface_id: str, *, status: str = "resolved") -> None:
        """Terminal transition + teardown envelope."""
        envelope = {"version": "v1.0", "deleteSurface": {"surfaceId": surface_id}}
        cancel_sub: uuid.UUID | None = None
        retired = None
        async with self._db.session() as session:
            surface = await self._get_own(session, surface_id)
            if surface is None:
                raise KeyError(surface_id)
            if surface.status != "live":
                return
            # F092.2 (codex P1): EVERY resolver — app.close, cap eviction in
            # _reconcile_cap, any future sweep — must retire a running agent
            # action, or its completion recomposes via the dedup_key and
            # recreates the surface that was just torn down. Doing it here,
            # at the single terminal transition, is what makes new resolvers
            # covered by construction rather than by remembering. The
            # session BLOCK is an in-process dict write (no connection), so
            # it lands BEFORE the terminal commit — the dedup window never
            # opens. The subtask CANCEL opens its own DB session and
            # therefore runs after this one closes (codex P1 round-11: a
            # nested session acquisition holds one pooled connection while
            # waiting for another — 15 concurrent closes could starve the
            # whole pool).
            cancel_sub = self._block_pending_action(surface)
            if (surface.dedup_key or "").startswith("page-ask:"):
                surface.app_spec = None
                await session.execute(delete(A2uiPage).where(A2uiPage.surface_id == surface_id))
            self.page_checks.pop(surface_id, None)
            surface.status = status
            surface.resolved_at = datetime.now(UTC)
            if surface.kind == "page":
                # Allow holds the question lock while waiting for the page lock.
                # Retire the matching draft in this transaction without taking that lock.
                await session.flush()
                retired = (await session.execute(
                    update(A2uiSurface)
                    .where(
                        A2uiSurface.agent_id == surface.agent_id,
                        A2uiSurface.kind == "approval_gate",
                        A2uiSurface.status == "live",
                        A2uiSurface.dedup_key == "page-ask:" + surface.dedup_key.removeprefix("page:"),
                        A2uiSurface.app_spec["page_request"]["previous"].astext == surface_id,
                    )
                    .values(status="expired", resolved_at=surface.resolved_at, app_spec=None)
                    .returning(A2uiSurface.surface_id, A2uiSurface.push_notified_at)
                )).one_or_none()
                if retired:
                    await session.execute(delete(A2uiPage).where(A2uiPage.surface_id == retired.surface_id))
                    removal = {"version": "v1.0", "deleteSurface": {"surfaceId": retired.surface_id}}
                    draft = A2uiOutbox(agent_id=surface.agent_id, surface_id=retired.surface_id, envelope=removal)
                    session.add(draft)
            # F097 dismiss site 1 of 3. Read BEFORE the commit (the attribute
            # is expired afterwards) and acted on AFTER it — a dismiss for a
            # transition that then rolled back would cancel a live card's
            # notification.
            was_pushed = surface.push_notified_at is not None
            row = A2uiOutbox(agent_id=surface.agent_id, surface_id=surface_id, envelope=envelope)
            session.add(row)
            await session.commit()
            seq = row.seq
        if retired:
            self._broadcast(draft.seq, removal)
            if retired.push_notified_at is not None:
                self._schedule_dismiss([retired.surface_id])
        self._broadcast(seq, envelope)
        if was_pushed:
            self._schedule_dismiss([surface_id])
        if cancel_sub is not None:
            subtasks = getattr(self._heart, "subtasks", None) if self._heart else None
            if subtasks is not None:
                try:
                    await subtasks.cancel(cancel_sub)
                except Exception:
                    logger.warning(
                        "F092.2 resolve-time subtask cancel failed", exc_info=True
                    )


    async def close(self, surface_id: str, status: str = "expired") -> None:
        """Retire a card under its surface lock (``resolve`` takes none).

        Harness Phase 3 §3.7: a card no longer live, or already deleted by
        retention (``resolve`` raises KeyError), counts as closed. Database
        work only — the tick holds the orchestrator lock while calling this.

        The per-surface lock is NOT reentrant: a caller already holding this
        card's lock (an action handler) must never call close() — return
        ``resolve_surface=True`` instead. Otherwise the handler deadlocks, and
        the tick then deadlocks on the same card under ``_lock``.
        """
        async with self.surface_lock(surface_id):
            try:
                await self.resolve(surface_id, status=status)
            except KeyError:
                return

    async def close_by_dedup_key(self, dedup_key: str, status: str = "expired") -> list[str]:
        """Close every live card carrying ``dedup_key``; returns their ids."""
        async with self._db.session() as session:
            ids = (
                await session.execute(
                    select(A2uiSurface.surface_id).where(
                        A2uiSurface.agent_id == self._settings.agent_id,
                        A2uiSurface.dedup_key == dedup_key,
                        A2uiSurface.status == "live",
                    )
                )
            ).scalars().all()
        for surface_id in ids:
            await self.close(surface_id, status)
        return list(ids)

    async def live_ids(self, surface_ids: Iterable[str]) -> set[str]:
        wanted = [s for s in surface_ids if s]
        if not wanted:
            return set()
        async with self._db.session() as session:
            rows = await session.execute(
                select(A2uiSurface.surface_id).where(
                    A2uiSurface.agent_id == self._settings.agent_id,
                    A2uiSurface.surface_id.in_(wanted),
                    A2uiSurface.status == "live",
                )
            )
            return set(rows.scalars().all())

    async def live_cards_by_prefix(self, prefix: str) -> list[tuple[str, str]]:
        """Every live card whose dedup key starts with ``prefix``, oldest first.

        No limit (Harness Phase 3 §3.7): a bounded page fills with healthy
        cards and never reaches the leaked ones behind them. For the DAG
        prefix the set is bounded by the parked cap times approvals per DAG.
        """
        async with self._db.session() as session:
            rows = await session.execute(
                select(A2uiSurface.surface_id, A2uiSurface.dedup_key)
                .where(
                    A2uiSurface.agent_id == self._settings.agent_id,
                    A2uiSurface.status == "live",
                    A2uiSurface.dedup_key.like(f"{prefix}%"),
                )
                .order_by(A2uiSurface.created_at)
            )
            return [(sid, key) for sid, key in rows.all()]

    async def live_data_model(self, dedup_key: str) -> dict | None:
        """The data model of this agent's live card with ``dedup_key``, or None when none is live. One read, no lock:
        a producer that rebuilds a card on a schedule compares it (a fingerprint) before it pushes."""
        async with self._db.session() as session:
            model = (
                await session.execute(
                    select(A2uiSurface.data_model)
                    .where(
                        A2uiSurface.agent_id == self._settings.agent_id,
                        A2uiSurface.dedup_key == dedup_key,
                        A2uiSurface.status == "live",
                    )
                    .order_by(A2uiSurface.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        return dict(model) if model is not None else None

    @staticmethod
    def _is_own_action_push(pending: Any, session_id: str | None) -> bool:
        """Is this push the pending agent action's own recompose? (F092.2 —
        matched by the stamp's subtask_id against the subtask session.)"""
        if not (isinstance(pending, dict) and pending.get("subtask_id") and session_id):
            return False
        try:
            sub_uuid = uuid.UUID(str(pending["subtask_id"]))
        except (TypeError, ValueError):
            return False
        return session_id == f"subtask-{sub_uuid.hex[:8]}"

    def _block_pending_action(self, surface: A2uiSurface) -> uuid.UUID | None:
        """Session-block a micro-app's running agent action; return the
        subtask id to cancel once the caller's DB session has closed.

        Sibling of actions.py's _retire_action_subtask (which the action
        handlers use with richer context); this is the resolve-time
        backstop and deliberately lives on the service because the service
        owns the terminal transition. The block is the deterministic layer
        (push_built refuses the blocked session either way); the deferred
        cancel is best-effort.
        """
        if (surface.kind or "") != "micro_app":
            return None
        pending = ((surface.data_model or {}).get("meta") or {}).get("pendingAction")
        if not isinstance(pending, dict) or not pending.get("subtask_id"):
            return None
        try:
            sub_uuid = uuid.UUID(str(pending["subtask_id"]))
        except (TypeError, ValueError):
            return None
        timeout = int(getattr(self._settings, "a2ui_agent_action_timeout_seconds", 300))
        # TTL covers the STAMPED window (codex P2): a restart with a lower
        # setting must not shrink the block below the persisted row's
        # actual execution timeout — cancellation does not preempt, and a
        # worker outliving the block could recreate the closed app.
        stamped = pending.get("timeout_s")
        if isinstance(stamped, (int, float)) and stamped > 0:
            timeout = max(timeout, int(stamped))
        self.block_push_session(f"subtask-{sub_uuid.hex[:8]}", ttl_seconds=timeout + 60)
        return sub_uuid

    async def expire_sweep(self) -> int:
        """Expire overdue surfaces + prune old rows. Returns surfaces expired.

        Spec 6.2 "silence counts": before a surface expires unactioned, a
        durable ``expired_unanswered`` record is written to a2ui_actions. It
        records that nobody answered; it is never consent. Rows written
        before 2026-10 carry the legacy ``no_objection`` label for the same
        event (see ``EXPIRED_UNANSWERED_ACTIONS``). (Linking
        that evidence into brain.decisions rides with the escalation
        integration, not this PR — a2ui_actions is the durable audit tier.)
        """
        # Fully triaged findings cards close BEFORE the expiry claims (codex
        # P1): an overdue card whose final resolve failed to deliver was
        # answered, so it must end resolved, never expired_unanswered.
        # Never lets a reconciliation failure abort expiry/retention for
        # every other surface (codex P1).
        try:
            closed = await self.close_triaged_findings_surfaces()
        except Exception:
            logger.warning("F092: findings-card reconciliation failed", exc_info=True)
            closed = 0
        if closed:
            logger.info("F092: closed %d fully-triaged findings card(s)", closed)

        now = datetime.now(UTC)
        agent_id = self._settings.agent_id
        async with self._db.session() as session:
            overdue_ids = (
                (
                    await session.execute(
                        select(A2uiSurface.surface_id).where(
                            A2uiSurface.agent_id == agent_id,
                            A2uiSurface.status == "live",
                            A2uiSurface.expires_at.is_not(None),
                            A2uiSurface.expires_at <= now,
                        )
                    )
                )
                .scalars()
                .all()
            )

        expired = 0
        for surface_id in overdue_ids:
            # Per-surface lock + atomic claim (codex P1, two layers): the
            # lock serializes with an in-flight action's whole dispatch, so
            # expiry cannot record an unanswered expiry while a handler is mid-run;
            # the UPDATE..WHERE live claim keeps the evidence write in the
            # same transaction as the flip, so a completed action and the
            # silence claim can never both land.
            async with self.surface_lock(surface_id):
                async with self._db.session() as session:
                    # A findings card triaged after the reconciliation above
                    # is left live for the next sweep to close, not expired.
                    current = await self._get_own(session, surface_id)
                    is_findings = (
                        current is not None
                        and current.kind == "heartbeat_findings"
                    )
                    observed_model = deepcopy(current.data_model) if is_findings else None
                    if is_findings and _card_triaged(observed_model):
                        continue
                    # Deadline REVALIDATED inside the claim (codex P1): a
                    # dedup refresh that ran while we waited for the lock
                    # moves expires_at into the future — claiming on
                    # liveness alone would delete the fresh card and record
                    # a false expired-unanswered row.
                    claim_now = datetime.now(UTC)
                    # Codex R4 P1: recheck triage atomically with the expiry
                    # claim. surface_lock is process-local and does not
                    # serialise across workers; a final Resolve/Dismiss on
                    # another worker can commit between the SELECT above and
                    # this UPDATE. Binding data_model == observed_model makes
                    # the claim a no-op when that happens — claimed[] will be
                    # empty and the loop `continue`s, leaving the card for
                    # the next sweep's close_triaged_findings_surfaces pass.
                    _expiry_extra = (
                        [A2uiSurface.data_model == observed_model]
                        if is_findings and observed_model is not None
                        else []
                    )
                    claimed = (
                        (
                            await session.execute(
                                update(A2uiSurface)
                                .where(
                                    A2uiSurface.surface_id == surface_id,
                                    A2uiSurface.agent_id == agent_id,
                                    A2uiSurface.status == "live",
                                    A2uiSurface.expires_at.is_not(None),
                                    A2uiSurface.expires_at <= claim_now,
                                    *_expiry_extra,
                                )
                                .values(status="expired", resolved_at=claim_now)
                                .returning(
                                    A2uiSurface.surface_id,
                                    A2uiSurface.dedup_key,
                                    # F097 dismiss site 2 of 3: carried out of
                                    # the claim itself, so only a surface this
                                    # sweep actually won is dismissed.
                                    A2uiSurface.push_notified_at,
                                )
                            )
                        )
                        .all()
                    )
                    if not claimed:
                        continue
                    if (claimed[0][1] or "").startswith("page-ask:"):
                        await session.execute(
                            update(A2uiSurface).where(A2uiSurface.surface_id == surface_id).values(app_spec=None)
                        )
                        await session.execute(delete(A2uiPage).where(A2uiPage.surface_id == surface_id))
                    was_pushed = claimed[0][2] is not None
                    # Harness Phase 3 §3.7: a DAG approval card's node is the
                    # record of what happened; after an outage longer than
                    # wait + grace this startup expiry would otherwise write
                    # "expired, unanswered" for a card that was answered.
                    # F099 Phase 3a: the same for an intention card (S1): the proposal or question row is the record.
                    if not (claimed[0][1] or "").startswith((_DAG_APPROVAL_PREFIX, _INTENTION_PREFIX)):
                        session.add(
                            A2uiAction(
                                agent_id=agent_id,
                                surface_id=surface_id,
                                action_name=EXPIRED_UNANSWERED,
                                actor="system:expiry",
                                context={"expired_at": now.isoformat()},
                                status="completed",
                                completed_at=now,
                            )
                        )
                    envelope = {"version": "v1.0", "deleteSurface": {"surfaceId": surface_id}}
                    row = A2uiOutbox(agent_id=agent_id, surface_id=surface_id, envelope=envelope)
                    session.add(row)
                    await session.commit()
                    seq = row.seq
                self._broadcast(seq, envelope)
                if was_pushed:
                    self._schedule_dismiss([surface_id])
                expired += 1

        async with self._db.session() as session:
            # F092.1 amendment to the retention invariant (rev-arch #3):
            # the age cutoff now applies to LIVE surfaces' rows too.
            # Micro-apps are the first surfaces that never expire
            # (expires_at NULL), so an app left open and refreshed on a
            # loop previously grew the outbox without bound — and once the
            # agent-wide gap cleared a2ui_outbox_replay_window, every
            # reconnect forced a full resync. Deleting old live-surface
            # rows is safe by construction: reconnect is hydration-first
            # (snapshots, not replay, are the source of truth) and the
            # per-surface upto watermark means a client never asks for
            # rows this old — a replay that does hit the gap returns the
            # resync control, which is exactly the hydration path.
            await session.execute(
                delete(A2uiOutbox).where(
                    A2uiOutbox.agent_id == agent_id,
                    A2uiOutbox.created_at < now - timedelta(hours=self._settings.a2ui_outbox_nonlive_retention_hours),
                )
            )
            retention_days = self._settings.a2ui_surface_retention_days
            if retention_days > 0:
                await session.execute(
                    delete(A2uiSurface).where(
                        A2uiSurface.agent_id == agent_id,
                        A2uiSurface.status != "live",
                        A2uiSurface.resolved_at.is_not(None),
                        A2uiSurface.resolved_at < now - timedelta(days=retention_days),
                    )
                )
            await session.commit()
        return expired

    async def close_triaged_findings_surfaces(self) -> int:
        """Resolve live heartbeat_findings cards whose findings are all answered.

        The action handler closes a card on its final resolve/dismiss; this
        catches the rest — cards triaged before that existed, and a final
        press whose resolve failed to deliver. Idempotent: only live cards
        whose every finding is resolve/dismiss are claimed, each under its
        surface lock with the check repeated inside the claim. Status is
        ``resolved`` (the user answered everything), with an ``auto_closed``
        audit row so the close is attributable to the sweep. One card that
        fails (e.g. a malformed legacy row) is logged and skipped, never
        aborting the rest.
        """
        agent_id = self._settings.agent_id
        async with self._db.session() as session:
            candidates = (
                await session.execute(
                    select(A2uiSurface.surface_id, A2uiSurface.data_model).where(
                        A2uiSurface.agent_id == agent_id,
                        A2uiSurface.status == "live",
                        A2uiSurface.kind == "heartbeat_findings",
                    )
                )
            ).all()

        closed = 0
        for surface_id, data_model in candidates:
            if not _card_triaged(data_model):
                continue
            try:
                if await self._close_triaged_card(surface_id):
                    closed += 1
            except Exception:
                logger.warning("F092: auto-close of %s failed; skipped", surface_id, exc_info=True)
        return closed

    async def _close_triaged_card(self, surface_id: str) -> bool:
        """Claim one fully triaged findings card as resolved; False if lost."""
        agent_id = self._settings.agent_id
        async with self.surface_lock(surface_id):
            async with self._db.session() as session:
                surface = await self._get_own(session, surface_id)
                if surface is None or surface.status != "live" or not _card_triaged(surface.data_model):
                    return False
                observed = deepcopy(surface.data_model)
                now = datetime.now(UTC)
                was_pushed = surface.push_notified_at is not None
                # Conditional claim (codex P2): surface_lock is
                # per-process, so a second sweeping process that read
                # the same live row must win nothing here. Bound to the
                # data model judged triaged (codex P1): a dedup refresh in
                # another process can swap in an all-open card between the
                # read and this UPDATE, and that card must stay live. The
                # nonce rotates on every dedup replacement, so it binds too.
                claimed = (
                    await session.execute(
                        update(A2uiSurface)
                        .where(
                            A2uiSurface.surface_id == surface_id,
                            A2uiSurface.agent_id == agent_id,
                            A2uiSurface.status == "live",
                            A2uiSurface.nonce == surface.nonce,
                            A2uiSurface.data_model == observed,
                        )
                        .values(status="resolved", resolved_at=now)
                        .returning(A2uiSurface.surface_id)
                    )
                ).all()
                if not claimed:
                    return False
                session.add(
                    A2uiAction(
                        agent_id=agent_id,
                        surface_id=surface_id,
                        action_name="auto_closed",
                        actor="system:sweep",
                        context={"reason": "every finding resolved or dismissed"},
                        status="completed",
                        completed_at=now,
                    )
                )
                envelope = {"version": "v1.0", "deleteSurface": {"surfaceId": surface_id}}
                row = A2uiOutbox(agent_id=agent_id, surface_id=surface_id, envelope=envelope)
                session.add(row)
                await session.commit()
                seq = row.seq
            self._broadcast(seq, envelope)
            if was_pushed:
                self._schedule_dismiss([surface_id])
            return True

    async def invalidate_heartbeat_surfaces(self) -> int:
        """Expire live heartbeat surfaces at process start (codex P2).

        The finding store is in-memory: after a restart every fingerprint a
        durable heartbeat surface references is gone, so each of its buttons
        would return "finding not found" for up to 72h. The surfaces are
        provably dead — expire them with an ``invalidated`` audit row (NOT
        ``expired_unanswered``: this is process loss, not user silence).
        """
        now = datetime.now(UTC)
        agent_id = self._settings.agent_id
        async with self._db.session() as session:
            claimed = (
                (
                    await session.execute(
                        update(A2uiSurface)
                        .where(
                            A2uiSurface.agent_id == agent_id,
                            A2uiSurface.status == "live",
                            A2uiSurface.origin == "heartbeat",
                        )
                        .values(status="expired", resolved_at=now)
                        # F097 dismiss site 3 of 3.
                        .returning(
                            A2uiSurface.surface_id, A2uiSurface.push_notified_at
                        )
                    )
                )
                .all()
            )
            pushed = [row[0] for row in claimed if row[1] is not None]
            teardowns = []
            for surface_id, _ in claimed:
                session.add(
                    A2uiAction(
                        agent_id=agent_id,
                        surface_id=surface_id,
                        action_name="invalidated",
                        actor="system:restart",
                        context={"reason": "finding store reset by process restart"},
                        status="completed",
                        completed_at=now,
                    )
                )
                envelope = {"version": "v1.0", "deleteSurface": {"surfaceId": surface_id}}
                row = A2uiOutbox(agent_id=agent_id, surface_id=surface_id, envelope=envelope)
                session.add(row)
                teardowns.append((row, envelope))
            await session.commit()

        for row, envelope in teardowns:
            self._broadcast(row.seq, envelope)
        self._schedule_dismiss(pushed)
        return len(claimed)

    # ---------------------------------------------------------------- reads

    async def live_index(self) -> dict:
        """Feed index for cold-start hydration. Never includes the nonce.

        The watermark is read BEFORE the surface list (codex P1): under READ
        COMMITTED each statement sees its own snapshot, so watermark-after
        could cover a create envelope for a surface the list query missed —
        the client would then floor past it and never learn of the surface.
        Watermark-first inverts the race into the harmless direction: a
        surface created in between appears in the list AND its envelope
        replays above the floor (idempotent re-apply).
        """
        async with self._db.session() as session:
            latest = await self._latest_visible_seq(session)
            surfaces = (
                (
                    await session.execute(
                        select(A2uiSurface)
                        .where(
                            A2uiSurface.agent_id == self._settings.agent_id,
                            A2uiSurface.status == "live",
                        )
                        .order_by(A2uiSurface.priority.desc(), A2uiSurface.created_at.desc())
                    )
                )
                .scalars()
                .all()
            )
        return {
            "latest_seq": latest,
            "surfaces": [
                {
                    "surface_id": s.surface_id,
                    "kind": s.kind,
                    "origin": s.origin,
                    "title": s.title,
                    "priority": s.priority,
                    "created_at": s.created_at.isoformat(),
                    "updated_at": s.updated_at.isoformat(),
                }
                for s in surfaces
            ],
        }

    async def snapshot(self, surface_id: str) -> tuple[dict, int] | None:
        """Full surface as a single createSurface envelope + its watermark.

        Returns ``(envelope, upto_seq)`` where ``upto_seq`` is the max outbox
        seq of THIS surface, read in the SAME statement as the row (a scalar
        subquery — one statement is one snapshot under READ COMMITTED). The
        client floors this surface at ``upto_seq`` (codex P2): an envelope
        committed after the index watermark but before this snapshot is
        already reflected in the returned state, and replaying it later
        would clobber input typed in the meantime.
        """
        upto_subq = (
            select(func.coalesce(func.max(A2uiOutbox.seq), 0))
            .where(A2uiOutbox.surface_id == surface_id)
            .scalar_subquery()
        )
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(A2uiSurface, upto_subq).where(
                        A2uiSurface.surface_id == surface_id,
                        A2uiSurface.agent_id == self._settings.agent_id,
                    )
                )
            ).one_or_none()
        if row is None:
            return None
        surface, upto_seq = row
        if surface.status != "live":
            return None
        envelope = self._create_envelope(
            surface.surface_id,
            surface.catalog_id,
            surface.components,
            surface.data_model,
            surface.nonce,
            surface.priority,
            (surface.app_spec or {}).get("theme"),
            surface.title,
        )
        return envelope, int(upto_seq)

    async def replay(self, since: int) -> list[tuple[int, dict]] | None:
        """Outbox rows after ``since``, lag-windowed.

        Content deltas replay only for live surfaces, but ``deleteSurface``
        teardowns replay REGARDLESS of surface status: a surface can resolve
        in the gap between the client's snapshot fetch and its SSE subscribe,
        and a live-only filter would drop the only event that removes the
        stale card (codex P2). Applying a teardown for an unknown surface is
        a no-op client-side.

        Returns None when the gap exceeds the replay window — the caller
        must tell the client to resync (hydration-first) instead.
        """
        cutoff = datetime.now(UTC) - timedelta(seconds=_LAG_WINDOW_SECONDS)
        async with self._db.session() as session:
            gap = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM nous_system.a2ui_outbox "
                        "WHERE seq > :since AND agent_id = :agent AND created_at <= :cutoff"
                    ),
                    {"since": since, "agent": self._settings.agent_id, "cutoff": cutoff},
                )
            ).scalar_one()
            if gap > self._settings.a2ui_outbox_replay_window:
                return None
            rows = (
                await session.execute(
                    select(A2uiOutbox.seq, A2uiOutbox.envelope)
                    .join(A2uiSurface, A2uiOutbox.surface_id == A2uiSurface.surface_id)
                    .where(
                        A2uiOutbox.seq > since,
                        A2uiOutbox.agent_id == self._settings.agent_id,
                        A2uiOutbox.created_at <= cutoff,
                        (A2uiSurface.status == "live") | A2uiOutbox.envelope.has_key("deleteSurface"),
                    )
                    .order_by(A2uiOutbox.seq)
                )
            ).all()
        return [(seq, env) for seq, env in rows]

    async def latest_seq(self) -> int:
        """Snapshot-consistent watermark: the TRUE max committed seq.

        Deliberately NOT lag-windowed (codex P2): hydration snapshots read
        current committed state, so every committed envelope's effect is
        already in what the client just fetched. A lag-windowed watermark
        excluded rows younger than 2s, and when those aged in they were
        REPLAYED — a redelivered createSurface replaced the local data model
        and destroyed input typed in that window. The lag window remains
        where it belongs: inside ``replay``'s reads, guarding the poll
        against out-of-order stragglers.
        """
        async with self._db.session() as session:
            return await self._latest_visible_seq(session)

    async def _latest_visible_seq(self, session: Any) -> int:
        latest = (
            await session.execute(
                text("SELECT coalesce(max(seq), 0) FROM nous_system.a2ui_outbox WHERE agent_id = :agent"),
                {"agent": self._settings.agent_id},
            )
        ).scalar_one()
        return int(latest)

    # ------------------------------------------------------------ broadcast

    def action_step(self, surface_id: str, task_id: str, step: dict[str, str] | None) -> None:
        """A live hint for one pending action. No surface writes, outbox ids, or replay history."""
        key = (surface_id, task_id)
        if step is None:
            self._steps.pop(key, None)
        else:
            self._steps[key] = step
        if key in self._cooling:
            self._changed.add(key)
        else:
            self._publish_step(key)

    def _publish_step(self, key: tuple[str, str]) -> None:
        self._cooling.add(key)
        for queue in self._subscribers:
            self._offer_step(queue, key)
        asyncio.get_running_loop().call_later(1, self._ready_for_step, key)

    def _ready_for_step(self, key: tuple[str, str]) -> None:
        self._cooling.discard(key)
        if key in self._changed:
            self._changed.remove(key)
            self._publish_step(key)  # coalesce to the latest value, including a clear

    def _offer_step(self, queue: asyncio.Queue, key: tuple[str, str]) -> None:
        if not queue.full():
            queue.put_nowait((None, {"surfaceId": key[0], "taskId": key[1], "step": self._steps.get(key)}))

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_SIZE)
        self._subscribers.add(q)
        for key in self._steps:
            self._offer_step(q, key)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def _broadcast(self, seq: int, envelope: dict) -> None:
        if "deleteSurface" in envelope:
            for listener in self.close_listeners:
                try:
                    listener()
                except Exception:
                    logger.exception("a close listener failed")
        for q in list(self._subscribers):
            try:
                q.put_nowait((seq, envelope))
            except asyncio.QueueFull:
                # Slow consumer: drop it and deliver the resync sentinel. The
                # queue is FULL here, so a bare put would raise again and the
                # sentinel would never arrive (codex P2: the stream drained
                # the stale buffer and then waited forever) — evict one
                # buffered item first to guarantee room.
                self._subscribers.discard(q)
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    q.put_nowait(None)
                except asyncio.QueueFull:
                    pass

    # ------------------------------------------------------------- plumbing

    def _schedule_bg(self, coro) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        task = loop.create_task(coro)
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    async def drain(self, timeout: float = 5.0) -> None:
        """Wait for the alerts and dismissals still being sent, and end those that take longer. Call before the
        database closes."""
        if pending := list(self._pending_tasks):
            _, late = await asyncio.wait(pending, timeout=timeout)
            for task in late:
                task.cancel()
            await asyncio.gather(*late, return_exceptions=True)

    async def _notify_telegram(self, title: str, surface_id: str, text: str | None = None) -> None:
        """One-line Telegram pointer with a deep link (best-effort).

        ``text`` (Harness Phase 3) replaces the title as the ping body — built
        only from strings already on the card, which the push censor checked.
        """
        token = self._settings.telegram_bot_token
        chat_id = self._settings.telegram_chat_id
        if not token or not chat_id:
            return
        base = (self._settings.a2ui_public_base_url or "").rstrip("/")
        link = f"{base}/companion#/s/{surface_id}" if base else f"/companion#/s/{surface_id}"
        try:
            async with httpx.AsyncClient() as client:
                await client.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": f"[companion] {text or title}\n{link}"},
                    timeout=10,
                )
        except Exception:
            logger.warning("F092 Telegram notification failed")


_CENSOR_CHUNK_CHARS = 1800
_CENSOR_CHUNK_OVERLAP = 200
# 48k, raised from 20k (2026-08-31): the check below is CHUNKED, so this cap
# is a cost bound, not a capability bound — worst case ~30 pattern checks per
# push at 1600-char steps, each one DB round-trip. 20k was sized for prose
# surfaces; a 3-chart dashboard's data model alone ran ~16k, leaving no room
# to raise the source budget without pushes failing closed at this gate.
_CENSOR_MAX_CHARS = 48_000


async def check_censors_chunked(heart: Any, text_in: str, *, where: str) -> str | None:
    """Run the censor check over the FULL text in overlapping chunks.

    A single ``[:2000]`` slice let prohibited text bypass an abort censor by
    sitting past the cut (codex P1) while handlers consumed the whole thing.
    Chunks overlap so a phrase straddling a boundary still matches. Text
    beyond the hard cap FAILS CLOSED — silently skipping a tail is exactly
    the bypass this exists to prevent.

    Returns the blocking reason, or None when the text passes. Shared by the
    push gate (SurfaceService) and the action gate (ActionRouter).
    """
    text_in = text_in.strip()
    if not text_in:
        return None
    if len(text_in) > _CENSOR_MAX_CHARS:
        return f"content too large to censor-check ({len(text_in)} chars; cap {_CENSOR_MAX_CHARS})"
    step = _CENSOR_CHUNK_CHARS - _CENSOR_CHUNK_OVERLAP
    for start in range(0, len(text_in), step):
        chunk = text_in[start : start + _CENSOR_CHUNK_CHARS]
        try:
            matches = await heart.check_censors(chunk, stops_only=True)
        except Exception:
            logger.warning("F092 censor check failed open on %s", where, exc_info=True)
            return None
        blocking = [m for m in matches if m.action in ("abort", "refuse")]
        if blocking:
            return blocking[0].reason or blocking[0].trigger_pattern
        if start + _CENSOR_CHUNK_CHARS >= len(text_in):
            break
    return None


def _flatten_strings(node: Any) -> str:
    """Collect every string in a JSON tree, bounded by SIZE, not depth.

    A depth cutoff silently dropped prose nested more than a few containers
    deep — bindable, renderable, and invisible to the censor gate (codex
    P1). Iterative walk, so arbitrarily deep valid JSON cannot recurse out;
    collection stops once the censor cap is exceeded, and the chunked
    checker then FAILS CLOSED on oversized content rather than skipping it.
    """
    parts: list[str] = []
    total = 0
    stack: list[Any] = [node]
    while stack and total <= _CENSOR_MAX_CHARS:
        current = stack.pop()
        if isinstance(current, str):
            parts.append(current)
            total += len(current) + 1
        elif isinstance(current, dict):
            # Keys too (codex P1): toDisplayString JSON-serializes bound
            # objects, so a prohibited phrase used as a KEY is rendered.
            stack.extend(k for k in current.keys() if isinstance(k, str))
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return " ".join(parts)


def _pointer_set(model: dict, pointer: str, value: Any) -> None:
    """RFC 6901 upsert into ``model``; ``value=None`` deletes the key.

    Missing intermediates are created: numeric-token children become lists,
    everything else objects (mirrored by the client's pointer.ts).
    """
    tokens = [t.replace("~1", "/").replace("~0", "~") for t in pointer.lstrip("/").split("/")]
    node: Any = model
    for i, token in enumerate(tokens[:-1]):
        nxt = tokens[i + 1]
        if isinstance(node, list):
            idx = int(token)
            while len(node) <= idx:
                node.append(None)
            if node[idx] is None or not isinstance(node[idx], (dict, list)):
                node[idx] = [] if nxt.isdigit() else {}
            node = node[idx]
        else:
            if token not in node or not isinstance(node[token], (dict, list)):
                node[token] = [] if nxt.isdigit() else {}
            node = node[token]
    last = tokens[-1]
    if isinstance(node, list):
        idx = int(last)
        if value is None:
            if 0 <= idx < len(node):
                node.pop(idx)
        else:
            while len(node) <= idx:
                node.append(None)
            node[idx] = value
    else:
        if value is None:
            node.pop(last, None)
        else:
            node[last] = value
