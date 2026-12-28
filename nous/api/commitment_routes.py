"""F111: the owner's close of a commitment over REST (``/drop C-n``, ``/done C-n`` in Telegram).

The ledger measures the agent, so the agent must not be able to close a row as the owner: its ``bash`` and
``run_python`` can reach this server on loopback. Each call therefore carries the owner's shared secret in
``X-Nous-Owner-Secret``, which the Telegram bot holds (``NOUS_OWNER_ROUTE_SECRET``, in the bot's process only); this
process holds only its SHA-256 (``NOUS_OWNER_ROUTE_SECRET_SHA256``), compared in constant time, so nothing the agent
can read here lets it forge the header. Without the digest the routes refuse every call (fail closed). The answer is
fixed vocabulary plus the id, never the row's text; the ``actor`` the bot sends is stored in the row's ``evidence``.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from nous.brain.commitments import CommitmentStore, clean_text, format_short_id, parse_short_id
from nous.heartbeat.commitment_watcher import CommitmentWatcher, parse_since
from nous.heartbeat.quiet_hours import in_quiet_hours

logger = logging.getLogger(__name__)

# The header the bot sends, and the env var that holds the secret in the bot's process (never in this one).
OWNER_SECRET_HEADER = "X-Nous-Owner-Secret"
OWNER_SECRET_ENV = "NOUS_OWNER_ROUTE_SECRET"
_ACTOR_MAX = 100
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")

# The owner's verb -> the status it sets and the close_reason it records.
_CLOSES: dict[str, tuple[str, str]] = {"drop": ("cancelled", "owner_drop"), "done": ("done", "owner_done")}


def owner_secret_matches(supplied: str | None, digest: str) -> bool:
    """True when ``supplied`` hashes to ``digest`` (hex SHA-256), compared in constant time. False when either is
    empty."""
    if not supplied or not digest:
        return False
    return hmac.compare_digest(hashlib.sha256(supplied.encode()).hexdigest(), digest)


def build_commitment_routes(
    *, database: Any, settings: Any, heartbeat_runner: Any = None, guard: Any = None
) -> list[Route]:
    """The owner's close routes, over a store for ``settings.agent_id``."""
    store = CommitmentStore(database, settings.agent_id)
    # The first field only: ``sha256sum`` prints the digest followed by "  -". A value that is not a str counts as
    # unset (fail closed).
    raw = settings.owner_route_secret_sha256
    fields = raw.split() if isinstance(raw, str) else []
    digest = fields[0].lower() if fields else ""
    problem: str | None = None
    if not digest:
        problem = "NOUS_OWNER_ROUTE_SECRET_SHA256 is not set"
    elif not _SHA256_HEX_RE.fullmatch(digest):
        problem = "NOUS_OWNER_ROUTE_SECRET_SHA256 is not a SHA-256 digest (64 hex characters)"
        digest = ""  # fail closed, and never a non-ASCII value in compare_digest (it raises)
    if problem:
        logger.warning(
            "F111: %s, so POST /commitments/{id}/drop|done refuses every call (Telegram /drop and /done will not work)",
            problem,
        )
    if os.environ.get(OWNER_SECRET_ENV):
        logger.warning(
            "F111: %s is set in the API process; it belongs to the Telegram bot only (the agent's run_python runs "
            "in this process and can read its environment)",
            OWNER_SECRET_ENV,
        )

    async def close(request: Request) -> JSONResponse:
        """POST /commitments/{short_id}/{drop|done}: 200 with the row's id and status (``changed`` false when it was
        already closed), 404 for an id no row has, 400 for an id that is not one, 403 without the owner's secret."""
        if not owner_secret_matches(request.headers.get(OWNER_SECRET_HEADER), digest):
            logger.warning(
                "F111: refused a commitment close: %s",
                problem or f"no valid {OWNER_SECRET_HEADER}",
            )
            return JSONResponse({"error": "forbidden"}, status_code=403)
        short_id = parse_short_id(str(request.path_params["short_id"]))
        verb = request.path_params["verb"]
        if verb not in _CLOSES:
            return JSONResponse({"error": "unknown action"}, status_code=404)
        if short_id is None:
            return JSONResponse({"error": "id must look like C-42"}, status_code=400)
        status, reason = _CLOSES[verb]
        try:
            body = await request.json()
        except ValueError:
            body = None
        actor = body.get("actor") if isinstance(body, dict) else None
        if not actor:
            logger.warning("F111: the close of %s names no actor; none is recorded", format_short_id(short_id))
        evidence = {"actor": clean_text(str(actor))[:_ACTOR_MAX]} if actor else None
        try:
            row, changed = await store.mark(short_id, status, close_reason=reason, evidence=evidence)
        except Exception:
            logger.exception("F111: closing commitment %s failed", format_short_id(short_id))
            return JSONResponse({"error": "the close could not be processed"}, status_code=500)
        if row is None:
            return JSONResponse({"error": "no such commitment"}, status_code=404)
        return JSONResponse({"short_id": row.label, "status": row.status, "changed": changed})

    async def status(request: Request) -> JSONResponse:
        now = datetime.now(UTC)
        data = runtime_status(settings, heartbeat_runner, now)
        data["wakes_today"] = await store.wakes_since(now.replace(hour=0, minute=0, second=0, microsecond=0))
        data.update(
            await store.status_snapshot(
                now, parse_since(settings.promise_watcher_since), reports_on=settings.promise_reports_mode == "on"
            )
        )
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    # The dashboard permits the owner's proxy. Telegram's close route still requires the owner secret.
    if guard is None:
        from nous.api.owner_guard import OwnerGuard

        guard = OwnerGuard(settings)
    return [
        guard.route("/commitments/status", status, methods=["GET"]),
        Route("/commitments/{short_id}/{verb}", close, methods=["POST"]),
    ]


def runtime_status(settings: Any, heartbeat: Any, now: datetime) -> dict[str, Any]:
    """Read the process that does the work. The watcher start time is never shown as a finished run."""
    watcher = heartbeat.commitment_watcher if heartbeat else None
    running = bool(heartbeat and heartbeat.is_running)
    configured = settings.promise_watcher_enabled and parse_since(settings.promise_watcher_since) is not None
    telegram = bool(settings.telegram_bot_token and settings.telegram_chat_id)
    updates = getattr(watcher, "updates_available", False) is True
    active = bool(watcher and watcher.active)
    stalled = active and watcher.stalled(now)
    last = watcher.last_tick_at if watcher and watcher.has_ticked else None
    next_check = last + timedelta(seconds=settings.promise_watcher_interval_seconds) if last and active else None
    wake = CommitmentWatcher.wake_checks(settings, bool(watcher and watcher.dag_wired))
    checks = []

    def check(key: str, labels: tuple[str, str], ok: bool, fix: str, detail: str = "") -> None:
        if fix.startswith("NOUS_"):
            fix += " (server setting, needs a restart)"
        checks.append({"key": key, "label": labels[0] if ok else labels[1], "ok": ok, "detail": detail, "fix": fix})

    check(
        "dashboard",
        ("Dashboard settings available", "Dashboard settings are off"),
        settings.autonomy_settings_enabled,
        "NOUS_AUTONOMY_SETTINGS_ENABLED",
    )
    check("heartbeat", ("Heartbeat is running", "Heartbeat is not running"), running, "NOUS_HEARTBEAT_ENABLED")
    missing = "The server did not start a promise watcher." if watcher is None else ""
    check(
        "watcher_enabled",
        ("Watcher enabled with a valid start date", "The watcher needs a valid start date or must be enabled"),
        watcher is not None and configured,
        "NOUS_PROMISE_WATCHER_SINCE" if settings.promise_watcher_enabled else "NOUS_PROMISE_WATCHER_ENABLED",
        missing or ("Use a date and time with a UTC offset." if not configured else ""),
    )
    check(
        "telegram",
        ("Updates are available" if updates else "Telegram is configured", "The watcher needs Updates or Telegram"),
        watcher is not None and (telegram or updates),
        "Enable companion chat or configure Telegram.",
        missing,
    )
    if stalled:
        detail = "No check has finished for more than three intervals."
    elif not active:
        detail = missing or "The watcher did not pass its start checks."
    else:
        detail = f"Last check {last:%H:%M} UTC." if last else "Waiting for the first check."
    check(
        "watcher_running",
        ("Promise watcher is running", "The promise watcher is not running normally"),
        active and not stalled,
        "NOUS_PROMISE_WATCHER_ENABLED",
        detail,
    )
    mode = settings.promise_gate_mode if settings.promise_gate_enabled else "off"
    check(
        "detection",
        ("Promise detection is on", "Promise detection is off"),
        mode != "off",
        "NOUS_PROMISE_GATE_MODE" if settings.promise_gate_enabled else "NOUS_PROMISE_GATE_ENABLED",
        f"Detection mode is {mode}.",
    )
    classification = settings.promise_gate_classifier_enabled
    check(
        "classification",
        ("AI classification is on", "AI classification is off"),
        classification,
        "NOUS_PROMISE_GATE_CLASSIFIER_ENABLED",
        "" if classification else "A promise that was only said is pinged, never acted on.",
    )
    check(
        "dag_wired",
        ("Workflow system is connected", "The workflow system is disconnected"),
        wake["dag_wired"],
        "NOUS_DAG_ENABLED",
    )
    check(
        "result_inbox", ("Result inbox is on", "Result inbox is off"), wake["result_inbox"], "NOUS_RESULT_INBOX_ENABLED"
    )
    check("intentions", ("Intentions are on", "Intentions are off"), wake["intentions"], "NOUS_INTENTIONS_ENABLED")
    check(
        "continuation", ("Continuation is on", "Continuation is off"), wake["continuation"], "NOUS_CONTINUATION_ENABLED"
    )
    check(
        "wake_mode",
        ("Act on overdue promises is on", "Act on overdue promises is off"),
        wake["wake_mode"],
        "promise_wake_mode",
    )
    check(
        "wake_limit",
        ("Daily limit is above zero", "The daily limit is zero"),
        wake["wake_limit"],
        "promise_wake_max_per_day",
    )
    return {
        "checks": checks,
        "can_act": running and configured and (telegram or updates) and active and not stalled and all(wake.values()),
        "last_check_at": last.isoformat() if last else None,
        "next_check_at": next_check.isoformat() if next_check else None,
        "in_quiet_hours": in_quiet_hours(settings, now),
        "quiet_start": settings.heartbeat_quiet_start,
        "quiet_end": settings.heartbeat_quiet_end,
        "wakes_limit": settings.promise_wake_max_per_day,
    }
