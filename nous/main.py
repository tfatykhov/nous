"""Nous agent entry point.

Initializes all components and starts the server:
  Settings -> Database -> Brain -> Heart -> CognitiveLayer -> Runner -> App -> Uvicorn

Uses Starlette lifespan to manage component lifecycle on the same
event loop as uvicorn (F2/F3 fix from 3-agent review).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.routing import Mount

from nous import team_task, worker_options
from nous.api.builtin_tools import register_builtin_tools
from nous.api.runner import AgentRunner
from nous.api.tools import ToolDispatcher, register_commit_tool, register_nous_tools
from nous.api.web_tools import register_web_tools
from nous.brain import Brain, continuation
from nous.brain.rebuild import Rebuild
from nous.cancellation import cancel_requested
from nous.cognitive import CognitiveLayer
from nous.config import Settings, register_shared_settings
from nous.events import Event, EventBus
from nous.heart import Heart
from nous.heart.temporal import exact_day_dates_on
from nous.log_redaction import configure_logging
from nous.loop_watchdog import start_event_loop_watchdog, stop_event_loop_watchdog
from nous.storage.database import Database
from nous.storage.migrator import run_migrations

if TYPE_CHECKING:
    from nous.a2ui.service import SurfaceService
    from nous.api.owner_chat import OwnerChat
    from nous.cognitive.ledger_store import LedgerStore
    from nous.heart.result_reconciler import TerminalSubtaskReconciler

logger = logging.getLogger(__name__)

# Seconds between two sweeps of a retention loop.
_RETENTION_SWEEP_INTERVAL_SECONDS = 86400
# Seconds the execution-ledger maintenance loop waits after a pass that failed.
_EXECUTION_LEDGER_RETRY_SECONDS = 60
# F108: seconds shutdown waits for the work-view writer's pending rows before the pool closes.
_WORK_VIEW_DRAIN_SECONDS = 5.0
# Seconds into a stop at which uvicorn ends the requests still open (a live stream, a waiting read), so the server's
# own shutdown below has time to run. docker-compose.yml's stop_grace_period leaves room for this and the shutdown.
GRACEFUL_SHUTDOWN_SECONDS = 15


async def _execution_ledger_maintenance_loop(
    settings: Settings, ledger_store: LedgerStore, runner: AgentRunner
) -> None:
    """Prune the execution ledger, sweep its orphaned rows and retry pending compensation cards."""
    from nous.cognitive.ledger_store import effective_orphan_threshold

    # Prune at startup (a process restarted daily must still prune -
    # the F091 lesson) and then at most daily; sweep stale pending rows
    # every interval; retry pending compensation cards (codex P1 #652).
    last_prune: float | None = None
    loop = asyncio.get_running_loop()
    while True:
        try:
            if (
                settings.execution_ledger_retention_days > 0
                or settings.execution_ledger_detail_retention_days > 0
            ) and (last_prune is None or loop.time() - last_prune >= 86400):
                pruned = await ledger_store.prune(
                    retention_days=settings.execution_ledger_retention_days,
                    detail_retention_days=settings.execution_ledger_detail_retention_days,
                )
                last_prune = loop.time()
                logger.info(
                    "Harness: execution ledger retention pruned %d rows, detail window %d days",
                    pruned,
                    settings.execution_ledger_detail_retention_days,
                )
            await asyncio.sleep(settings.execution_ledger_sweep_interval_seconds)
            await ledger_store.mark_orphans_unknown(
                older_than_seconds=effective_orphan_threshold(settings),
            )
            # codex P1 on #652: retry pending compensation cards that
            # failed to publish on the original call.
            try:
                published = await runner.sweep_pending_cards()
                if published:
                    logger.info("Harness: retried %d pending compensation card(s)", published)
            except Exception:
                logger.warning("Harness: sweep_pending_cards failed", exc_info=True)
        except asyncio.CancelledError:
            if cancel_requested():
                break
            logger.exception("Harness: execution ledger maintenance was cancelled from within — the loop continues")
            await asyncio.sleep(_EXECUTION_LEDGER_RETRY_SECONDS)
        except Exception:
            logger.warning("Harness: execution ledger maintenance failed", exc_info=True)
            await asyncio.sleep(_EXECUTION_LEDGER_RETRY_SECONDS)


async def _retrieval_log_retention_loop(settings: Settings, database: Database) -> None:
    """Delete this agent's retrieval-log rows that are past their retention."""
    # Sweep once at startup, THEN daily. These rows are 10-100x
    # larger than context_log's, so a process restarted daily would
    # never prune under a sleep-first loop.
    first = True
    while True:
        try:
            if first:
                first = False
            else:
                await asyncio.sleep(_RETENTION_SWEEP_INTERVAL_SECONDS)
            days = settings.retrieval_telemetry_retention_days
            async with database.session() as s:
                from sqlalchemy import text

                # agent-scoped: the table is agent-scoped and the
                # retention setting is per-process, so an unscoped
                # DELETE lets a default-configured agent destroy
                # the rows of one configured to keep them longer.
                await s.execute(
                    text(
                        "DELETE FROM nous_system.retrieval_log "
                        "WHERE agent_id = :agent_id "
                        "AND timestamp < now() - make_interval(days => :d)"
                    ),
                    {"d": days, "agent_id": settings.agent_id},
                )
                await s.commit()
            logger.info(
                "F091: retrieval_log retention sweep (>%dd, agent=%s) done",
                days,
                settings.agent_id,
            )
        except asyncio.CancelledError:
            if cancel_requested():
                break
            logger.exception("F091: retrieval retention sweep was cancelled from within — the loop continues")
        except Exception:
            logger.debug("F091: retrieval retention sweep failed", exc_info=True)


def _build_retrieval_logger(settings: Settings, database: Database) -> Any:
    """Build the retrieval ring and its asynchronous Postgres writer."""
    from nous.observability.retrieval_logger import RetrievalLogger

    # Latch so only the FIRST write failure logs at ERROR (list, not bool,
    # so the closure can mutate it without `nonlocal`).
    _retrieval_write_failed: list[bool] = []

    async def _write_retrieval_log(payload: dict):
        try:
            async with database.session() as s:
                from sqlalchemy import text

                await s.execute(
                    text(
                        "INSERT INTO nous_system.retrieval_log "
                        "(id, agent_id, session_id, turn_number, trace_id, path, query, timestamp, "
                        "duration_ms, legs, excluded_types, n_candidates, n_rendered, "
                        "n_expansions, disposition_counts, candidates, expansions, truncated) "
                        "VALUES (:id, :agent_id, :sid, :turn, :trace, :path, :query, :at, "
                        ":dur, :legs, :excl, :n_cand, :n_rend, :n_exp, :disp, "
                        ":cands, :exps, :trunc)"
                    ),
                    {
                        "id": payload["id"],
                        "agent_id": payload.get("agent_id") or settings.agent_id,
                        "sid": payload.get("session_id"),
                        "turn": payload.get("turn_number"),
                        "trace": payload.get("trace_id"),
                        "path": payload.get("path", "pipeline"),
                        "query": payload.get("query"),
                        "at": datetime.fromisoformat(payload["timestamp"]),
                        "dur": payload.get("duration_ms"),
                        "legs": json.dumps(payload.get("legs", [])),
                        "excl": json.dumps(payload.get("excluded_types", [])),
                        "n_cand": payload.get("n_candidates", 0),
                        "n_rend": payload.get("n_rendered", 0),
                        "n_exp": payload.get("n_expansions", 0),
                        "disp": json.dumps(payload.get("disposition_counts", {})),
                        # NULL (not '[]') when unsampled, so "not captured" is
                        # distinguishable from "captured, found nothing".
                        "cands": (
                            json.dumps(payload["candidates"]) if payload.get("candidates") is not None else None
                        ),
                        "exps": json.dumps(payload.get("expansions", [])),
                        "trunc": payload.get("truncated", False),
                    },
                )
                await s.commit()
        except Exception:
            # First failure at ERROR, the rest at DEBUG. Swallowing every
            # one at DEBUG meant an unapplied migration 070 (or a renamed
            # column) showed up only as "No retrievals recorded yet" on the
            # dashboard, with nothing above info to explain the silence.
            if not _retrieval_write_failed:
                _retrieval_write_failed.append(True)
                logger.error(
                    "F091: retrieval log write failed — telemetry will not "
                    "persist. Is migration 070 applied? Further failures "
                    "log at DEBUG.",
                    exc_info=True,
                )
            else:
                logger.debug("F091: retrieval log write failed", exc_info=True)

    return RetrievalLogger(
        db_writer=_write_retrieval_log,
        enabled=True,
        candidate_sample_rate=settings.retrieval_telemetry_candidate_sample_rate,
        snippet_chars=settings.retrieval_telemetry_snippet_chars,
        max_candidates=settings.retrieval_telemetry_max_candidates,
        ring_size=settings.retrieval_telemetry_ring_size,
        agent_id=settings.agent_id,
        query_chars=settings.retrieval_telemetry_query_chars,
    )


def _build_context_logger(settings: Settings, database: Database) -> Any:
    """F035.4: the context logger, its in-memory ring and its ``context_log`` writes.

    F108 cutover: with ``NOUS_MODEL_CALL_LOG_ENABLED`` on, the model-call table is the one recorder, so the logger
    writes no ``context_log`` row (no INSERT, no response UPDATE). Its ring stays: the context endpoints' table view
    serves a call's full payload and section text from it when the text store has none. Dropping the setting brings
    the writes back; the retention sweep keeps running either way, so the old rows age out."""
    from nous.observability.context_logger import ContextLogger

    async def _write_context_log(entry):
        try:
            async with database.session() as s:
                from sqlalchemy import text

                await s.execute(
                    text(
                        "INSERT INTO nous_system.context_log "
                        "(id, agent_id, session_id, turn_number, call_type, model, frame_id, trace_id, "
                        "token_breakdown, total_tokens_est, context_window_size, utilization_pct, "
                        "sections_present, tools_count, tool_names, messages_count, message_roles, "
                        "loaded_facts, loaded_decisions, loaded_procedures, loaded_episodes, recent_conversations) "
                        "VALUES (:id, :agent_id, :sid, :turn, :ctype, :model, :frame, :trace, "
                        ":breakdown, :total, :window, :util, :sections, :tools_c, :tool_names, "
                        ":msg_c, :msg_roles, :facts, :decisions, :procedures, :episodes, :conversations)"
                    ),
                    {
                        "id": entry.id,
                        "agent_id": settings.agent_id,
                        "sid": entry.session_id,
                        "turn": entry.turn_number,
                        "ctype": entry.call_type,
                        "model": entry.model,
                        "frame": entry.frame_id,
                        "trace": entry.trace_id,
                        "breakdown": json.dumps(entry.token_breakdown),
                        "total": entry.total_tokens_est,
                        "window": entry.context_window_size,
                        "util": entry.utilization_pct,
                        "sections": entry.sections_present,
                        "tools_c": entry.tools_count,
                        "tool_names": entry.tool_names,
                        "msg_c": entry.messages_count,
                        "msg_roles": json.dumps(entry.message_roles),
                        "facts": entry.loaded_facts,
                        "decisions": entry.loaded_decisions,
                        "procedures": entry.loaded_procedures,
                        "episodes": entry.loaded_episodes,
                        "conversations": entry.recent_conversations,
                    },
                )
                await s.commit()
        except Exception:
            logger.debug("F035.4: context log write failed", exc_info=True)

    async def _update_context_log(entry):
        # Audit OB-3: persist the response-side columns set by
        # update_response (the INSERT at log() time predates the response).
        try:
            async with database.session() as s:
                from sqlalchemy import text

                await s.execute(
                    text(
                        "UPDATE nous_system.context_log SET "
                        "input_tokens_actual = :in_tok, output_tokens = :out_tok, "
                        "cache_creation = :cc, cache_read = :cr, "
                        "duration_ms = :dur, stop_reason = :stop "
                        "WHERE id = :id"
                    ),
                    {
                        "in_tok": entry.input_tokens_actual,
                        "out_tok": entry.output_tokens,
                        "cc": entry.cache_creation_tokens,
                        "cr": entry.cache_read_tokens,
                        "dur": entry.duration_ms,
                        "stop": entry.stop_reason,
                        "id": entry.id,
                    },
                )
                await s.commit()
        except Exception:
            logger.debug("OB-3: context log response update failed", exc_info=True)

    cutover = settings.model_call_log_enabled
    return ContextLogger(
        db_writer=None if cutover else _write_context_log,
        full_payload_enabled=settings.context_log_full_payload,
        ring_size=settings.context_log_ring_size,
        max_total=settings.context_log_max_total,
        db_updater=None if cutover else _update_context_log,
    )


async def _context_log_retention_loop(settings: Settings, database: Database) -> None:
    """Delete context-log and behavior-snapshot rows that are past their retention."""
    while True:
        try:
            await asyncio.sleep(_RETENTION_SWEEP_INTERVAL_SECONDS)  # daily
            days = settings.context_log_retention_days
            async with database.session() as s:
                from sqlalchemy import text

                await s.execute(
                    text("DELETE FROM nous_system.context_log WHERE timestamp < now() - make_interval(days => :d)"),
                    {"d": days},
                )
                await s.execute(
                    text(
                        "DELETE FROM nous_system.behavior_snapshots WHERE timestamp < now() - make_interval(days => :d)"
                    ),
                    {"d": days},
                )
                await s.commit()
            logger.info("OB-1: context_log/behavior_snapshots retention sweep (>%dd) done", days)
        except asyncio.CancelledError:
            if cancel_requested():
                break
            logger.exception("OB-1: retention sweep was cancelled from within — the loop continues")
        except Exception:
            logger.debug("OB-1: retention sweep failed", exc_info=True)


def _work_view_sweeps(settings: Settings) -> tuple[bool, bool, bool]:
    """F108: ``(tool calls, model calls, model-call text)``, which work-view records the retention loop sweeps: a log
    that is on, with a retention of at least one day (0 days would delete every row, so it means no sweep). The text
    is swept by its retention whatever ``NOUS_MODEL_CALL_TEXT_ENABLED`` says, so text turned off still goes on time."""
    return (
        settings.tool_call_log_enabled and settings.tool_call_retention_days > 0,
        settings.model_call_log_enabled and settings.model_call_retention_days > 0,
        settings.model_call_text_retention_days > 0,
    )


def _tool_call_text_swept(settings: Settings) -> bool:
    """F108: whether the loop clears ``tool_call_log.result_text``: while the tool-call log is on (the recorder writes
    it) with a text retention of at least one day, whatever the row retention says (rows kept forever still lose the
    full result)."""
    return settings.tool_call_log_enabled and settings.model_call_text_retention_days > 0


def _sweep_model_routes(settings: Settings) -> bool:
    providers = getattr(settings, "_model_providers", None)
    return bool(providers and providers.revision and settings.model_call_retention_days > 0)


async def _work_view_retention_needed(settings: Settings, database: Database) -> bool:
    """F108: whether to start the work-view retention loop: while a log is swept; while the text is kept by a
    retention and is being recorded (both text settings on), even on an empty database; and otherwise, when nothing
    can write new text, while this agent still has text (one EXISTS query at startup), so text stored before the
    text was turned off is never kept past its retention. A failed check starts the loop."""
    tool_calls, model_calls, model_call_text = _work_view_sweeps(settings)
    if _sweep_model_routes(settings):
        return True
    if tool_calls or model_calls or _tool_call_text_swept(settings):
        return True
    if not model_call_text:
        return False
    if settings.model_call_log_enabled and settings.model_call_text_enabled:
        return True
    from nous.observability.work_view_retention import has_model_call_text

    try:
        return await has_model_call_text(database, settings.agent_id)
    except Exception:
        logger.warning("F108: could not check for model-call text to sweep; the retention loop starts", exc_info=True)
        return True


async def _work_view_retention_loop(settings: Settings, database: Database) -> None:
    """F108: delete this agent's work-view rows that are past their retention, at startup and then daily: the
    tool-call and turn rows while the tool-call log is on, the model-call rows while the model-call log is on, the
    model-call text whatever its flag says, each by its own retention and in its own try, so one failing sweep never
    skips another."""
    from nous.observability.work_view_retention import (
        sweep_model_call_text,
        sweep_model_calls,
        sweep_model_routes,
        sweep_tool_call_text,
        sweep_tool_calls,
    )

    tool_calls, model_calls, model_call_text = _work_view_sweeps(settings)
    # Sweep once at startup, THEN daily, as the retrieval-log loop does: a process restarted more often than once a
    # day would never prune under a sleep-first loop.
    first = True
    while True:
        try:
            if first:
                first = False
            else:
                await asyncio.sleep(_RETENTION_SWEEP_INTERVAL_SECONDS)
            if tool_calls:
                try:
                    days = settings.tool_call_retention_days
                    deleted = await sweep_tool_calls(database, settings.agent_id, days)
                    logger.info(
                        "F108: tool_call_log/agent_turn_log retention sweep (>%dd, agent=%s) deleted %s",
                        days,
                        settings.agent_id,
                        deleted,
                    )
                except Exception:
                    # WARNING, not DEBUG: a sweep that keeps failing lets both tables grow without bound.
                    logger.warning("F108: tool-call retention sweep failed", exc_info=True)
            if _tool_call_text_swept(settings):
                # The full results go by the text retention, whatever the text flag says.
                try:
                    days = settings.model_call_text_retention_days
                    cleared = await sweep_tool_call_text(database, settings.agent_id, days)
                    logger.info(
                        "F108: tool_call_log result_text sweep (>%dd, agent=%s) cleared %s",
                        days,
                        settings.agent_id,
                        cleared,
                    )
                except Exception:
                    logger.warning("F108: tool-call full-result retention sweep failed", exc_info=True)
            if _sweep_model_routes(settings):
                try:
                    await sweep_model_routes(database, settings.agent_id, settings.model_call_retention_days)
                except Exception:
                    logger.warning("Model route retention sweep failed", exc_info=True)
            if model_calls:
                try:
                    days = settings.model_call_retention_days
                    deleted = await sweep_model_calls(database, settings.agent_id, days)
                    logger.info(
                        "F108: model_call_log retention sweep (>%dd, agent=%s) deleted %s",
                        days,
                        settings.agent_id,
                        deleted,
                    )
                except Exception:
                    logger.warning("F108: model-call retention sweep failed", exc_info=True)
            if model_call_text:
                try:
                    days = settings.model_call_text_retention_days
                    deleted = await sweep_model_call_text(database, settings.agent_id, days)
                    logger.info(
                        "F108: model-call text retention sweep (>%dd, agent=%s) deleted %s",
                        days,
                        settings.agent_id,
                        deleted,
                    )
                except Exception:
                    logger.warning("F108: model-call text retention sweep failed", exc_info=True)
        except asyncio.CancelledError:
            if cancel_requested():
                break
            logger.exception("F108: work-view retention sweep was cancelled from within — the loop continues")


async def _promise_gate_log_retention_loop(settings: Settings, database: Database) -> None:
    """F111 PR B1: delete this agent's ``promise_gate_log`` rows past ``NOUS_PROMISE_GATE_LOG_RETENTION_DAYS``, at
    startup and then daily. The ledger (``brain.commitments``) is never touched."""
    from nous.observability.work_view_retention import sweep_promise_gate_log

    first = True
    while True:
        try:
            if first:
                first = False
            else:
                await asyncio.sleep(_RETENTION_SWEEP_INTERVAL_SECONDS)
            days = settings.promise_gate_log_retention_days
            deleted = await sweep_promise_gate_log(database, settings.agent_id, days)
            logger.info("F111: promise_gate_log retention sweep (>%dd) deleted %s", days, deleted)
        except asyncio.CancelledError:
            if cancel_requested():
                break
            logger.exception("F111: promise_gate_log retention sweep was cancelled from within; the loop continues")
        except Exception:
            # WARNING, not DEBUG: a sweep that keeps failing lets the log grow without bound.
            logger.warning("F111: promise_gate_log retention sweep failed", exc_info=True)


async def _owner_chat_retention_loop(owner_chat: OwnerChat) -> None:
    """F127: delete the owner chat's messages past a year, at startup and then daily, the switch on or off."""
    first = True
    while True:
        try:
            if first:
                first = False
            else:
                await asyncio.sleep(_RETENTION_SWEEP_INTERVAL_SECONDS)
            logger.info("F127: chat retention sweep deleted %d message(s)", await owner_chat.sweep())
        except asyncio.CancelledError:
            if cancel_requested():
                break
            logger.exception("F127: chat retention sweep was cancelled from within; the loop continues")
        except Exception as exc:
            # WARNING, by class only: the error text of the database may quote what it holds.
            logger.warning("F127: chat retention sweep failed (%s)", type(exc).__name__)


async def _sweep_night_questions(surface_service, *, disable=False):
    from nous.heart.night_question import sweep

    try:
        await sweep(surface_service, disable=disable)
    except Exception as exc:
        logger.warning("Night question sweep failed (%s)", type(exc).__name__)


async def _a2ui_sweep_loop(settings: Settings, surface_service: SurfaceService) -> None:
    """Expire companion surfaces: once at startup, then every sweep interval."""
    # Sweep once at startup, then periodically. The sweep must run
    # unobserved: expiry records "expired, unanswered" (spec 6.2:
    # silence counts, and is never consent) even if no client ever
    # connects, so it cannot be piggybacked on client activity.
    first = True
    while True:
        try:
            if first:
                first = False
                # Restart invalidation: live heartbeat surfaces
                # reference an in-memory finding store that no longer
                # exists — every button on them is dead. Expire them
                # up front instead of serving 72h of "not found".
                stale = await surface_service.invalidate_heartbeat_surfaces()
                if stale:
                    logger.info("F092: invalidated %d stale heartbeat surface(s)", stale)
            else:
                await asyncio.sleep(settings.a2ui_sweep_interval_seconds)
            await _sweep_night_questions(surface_service)
            expired = await surface_service.expire_sweep()
            if expired:
                logger.info("F092: expiry sweep expired %d surface(s)", expired)
        except asyncio.CancelledError:
            if cancel_requested():
                break
            logger.exception("F092: expiry sweep was cancelled from within — the loop continues")
        except Exception:
            logger.warning("F092: expiry sweep failed", exc_info=True)


async def _result_reconciler_loop(reconciler: TerminalSubtaskReconciler) -> None:
    """F098: run the terminal-subtask reconciler at startup, then every interval."""
    from nous.heart import result_reconciler

    # Startup first: a worker cancelled at shutdown lost its inbox write in
    # the previous process, and this is what repairs it.
    first = True
    while True:
        try:
            if first:
                first = False
            else:
                await asyncio.sleep(result_reconciler.RECONCILE_INTERVAL_SECONDS)
            await reconciler.run_once()
        except asyncio.CancelledError:
            if cancel_requested():
                break
            logger.exception("F098: result reconciler was cancelled from within — the loop continues")
        except Exception:
            logger.warning("F098: result reconciler tick failed", exc_info=True)


def _warn_on_f098_flags(settings: Settings) -> None:
    """F098: warn about flag combinations that leave part of a feature unreachable."""
    if settings.result_memory_enabled and not settings.episode_chunks_enabled:
        # The writer stores chunks either way, so they become searchable once the flag is on.
        logger.warning(
            "NOUS_RESULT_MEMORY_ENABLED=true but NOUS_EPISODE_CHUNKS_ENABLED=false: subtask result chunks "
            "are stored but not searchable until NOUS_EPISODE_CHUNKS_ENABLED=true (recall's chunk leg is off). "
            "Result episodes are searchable."
        )


def _gate_continuation_flag(settings: Settings) -> None:
    """F099 Phase 2: keep NOUS_CONTINUATION_ENABLED off in a build that has no runner.

    With the flag on and no runner, a continue result is written keyed by its
    intention alone and nothing claims it (G6). The gate lives here and not in
    a Settings validator because config.py must not import nous.brain. PR-2e
    set CONTINUATION_RUNNER_READY, so the gate lets the flag through; it stays
    as the guard of any build that clears the constant.
    """
    if settings.continuation_enabled and not continuation.CONTINUATION_RUNNER_READY:
        logger.warning(
            "NOUS_CONTINUATION_ENABLED=true but the continuation runner is not shipped in this build; "
            "continuation stays OFF."
        )
        object.__setattr__(settings, "continuation_enabled", False)


def _start_entry_notice(app: Starlette, settings: Settings) -> asyncio.Task | None:
    """In NOUS_OWNER_ENTRY_MODE=warn, the loop that sends the owner one Telegram line a day with the count of calls to
    chat or the MCP server that carried no proof (nous/api/entry_gate.py). None in another mode or without Telegram."""
    gate = getattr(app.state, "entry_gate", None)
    if gate is None or gate.mode != "warn":
        return None
    send = _telegram_text_push(settings, raise_errors=True)
    if send is None:
        logger.info("Telegram is not configured: the count of calls that carried no proof is in the log only")
        return None
    return asyncio.create_task(gate.daily_notice_loop(send), name="owner-entry-notice")


async def _entry_notice_at_shutdown(app: Starlette, settings: Settings) -> None:
    """In NOUS_OWNER_ENTRY_MODE=warn with Telegram configured: the pending count of calls that carried no proof, sent
    once at a graceful shutdown (at most a few seconds; nous/api/entry_gate.py)."""
    gate = getattr(app.state, "entry_gate", None)
    if gate is None or gate.mode != "warn":
        return
    send = _telegram_text_push(settings, raise_errors=True)
    if send is not None:
        await gate.notice_at_shutdown(send)


async def _stop_task(task: asyncio.Task | None) -> None:
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _telegram_text_push(settings: Settings, *, raise_errors: bool = False) -> Callable[[str], Awaitable[bool]] | None:
    """A raw Telegram text sender for the rollback's no-inbox fallback, or None when Telegram is not configured. With
    ``raise_errors`` a failed send raises to the caller instead of being logged here (the entry gate's notices log its
    class only)."""
    token, chat_id = settings.telegram_bot_token, settings.telegram_chat_id
    if not token or not chat_id:
        return None

    async def push(text: str) -> bool:
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": text[: continuation.RAW_PUSH_CHARS]},
                    timeout=10,
                )
            return response.status_code < 400
        except Exception:
            if raise_errors:
                raise
            logger.warning("F099: the rollback's Telegram push failed", exc_info=True)
            return False

    return push


async def _rollback_continuation(settings: Settings, database: Database) -> None:
    """F099 spec 4.3 item 6: runs at every start with the continuation flag off. A failure is
    logged and retried at the next start: it never blocks startup."""
    try:
        report = await continuation.rollback_at_startup(database, settings, telegram_push=_telegram_text_push(settings))
    except Exception:
        logger.warning("F099: the continuation rollback failed; it is retried at the next start", exc_info=True)
        return
    if report.closed or report.rerouted_rows or report.expired_proposals or report.pushed_raw or report.undeliverable:
        logger.info(
            "F099: continuation rollback closed %d intention(s), re-routed %d result(s), expired %d proposal(s), "
            "sent %d raw result(s) by Telegram, marked %d result(s) delivered that had nowhere to go",
            report.closed,
            report.rerouted_rows,
            report.expired_proposals,
            report.pushed_raw,
            report.undeliverable,
        )


async def _build_continuation_runner(
    settings: Settings, *, database: Database, runner: Any, heart: Any, brain: Any, bus: Any, dispatcher: Any
) -> Any | None:
    """F099 Phase 2c: build and wire the continuation runner (NOT started), or None.

    A runner exists only when continuation is on AND this build may run it
    (``continuation.CONTINUATION_RUNNER_READY``, True since PR-2e). ``_gate_continuation_flag``
    already forces the flag off while the constant is False; this is the second guard, so a change to the
    gate alone cannot start a runner. With either off, nothing is constructed: no loop, no sweep, no
    push, no reconciler pass. The runner is returned unstarted: `create_components` starts it as its LAST
    statement, once the tools it may offer (spawn, DAG) and every other component exist; a root that is already
    due would otherwise be claimed in the first sweep and offered no `spawn_task`.
    """
    if not (settings.continuation_enabled and continuation.CONTINUATION_RUNNER_READY):
        return None
    from nous.handlers.continuation_publisher import OwnerPublisher
    from nous.handlers.continuation_runner import ContinuationRunner

    continuation_runner = ContinuationRunner(
        database=database,
        settings=settings,
        runner=runner,
        heart=heart,
        brain=brain,
        bus=bus,
        dispatcher=dispatcher,
        publisher=OwnerPublisher(database=database, settings=settings),
    )
    if bus is not None:
        bus.on("intention.result_ready", continuation_runner.on_result_ready)
    # 2e: the owner's cancel reaches every tool call. The view is loaded BEFORE any loop or worker runs, so a restart
    # forgets no cancel; the DAG cancel is bound later, where the orchestrator is built (this runs before it).
    runner.set_cancelled_roots(continuation_runner.root_is_cancelled)
    try:
        await continuation_runner.load_cancelled_roots()
    except Exception:
        # The migrations just ran on this database, so this is improbable; the build must not fail for it: start()
        # loads the view again, and every sweep refreshes it.
        logger.warning("F099: could not load the cancelled roots; start() loads them again", exc_info=True)
    return continuation_runner


def _bind_goal_commands(view: Any, runner: Any) -> None:
    """Bind the commands hook (``view.commands_for``) to the runner. The runner asks it when it offers bash, when it
    authorizes a bash call and again right before the dispatch, and hands the dispatcher that last answer, which
    sets the command's environment."""
    runner.set_goal_commands(view.commands_for)


def _build_goals(
    settings: Settings,
    *,
    database: Database,
    heart: Heart,
    continuation_runner: Any | None,
    runner: Any = None,
    dispatcher: Any = None,
    api_client: Any = None,
    bus: Any = None,
) -> Any | None:
    """F114: with ``NOUS_GOALS_ENABLED`` on (its validator turns it off unless continuation, intentions, the result
    inbox and subtasks are on) and a continuation runner, build the one goal driver and bind the three goal hooks: a
    goal session's REPORT goes to the goal's journal (``continuation.set_goal_report_channel``), a session with a team
    has its goal's planning rounds and tokens (``continuation.set_chain_limits``), its decision turn
    sees its goal and gets the goal tools (``set_goal_turns``), a team's task the owner said yes to is started
    (``set_team_start``), a team task's run finds its record
    (``team_task.set_task_loader``), a team's log is copied after each committed arrival (``TeamLog.on_arrival`` on
    ``bus``), and the runner keeps goal chains out of the owner's reserved slots
    (``set_goals``). Its loop is started by the caller, after the runner's. None otherwise: nothing of
    the chain is imported or bound.

    F115 per-goal tools: with ``NOUS_GOAL_TOOL_GRANTS_ENABLED`` on as well (its validator needs the autonomy settings
    and the tool guard), the view of the goals' tool grants is built here, handed to the chain and the driver
    (``goal_driver.tool_grants``) and bound to ``runner`` (``set_goal_lift``); the caller reads it the first time.
    Off: nothing of it is imported or bound.

    With ``NOUS_GOAL_COMMANDS_ENABLED`` on as well (its validator needs the grants and the owner's entry gate) and
    a ``dispatcher``, the view also reads which goals may run any command, and its ``commands_for`` is bound to the
    runner (``_bind_goal_commands``). The driver gets the sweeper of the goals' modes
    (``nous.goals.modes.ModeSweeper``) either way: with the flag off it only returns every goal to contained when it
    starts.

    With ``NOUS_GOALS_PACING_ENABLED`` on as well, one line logs the zone of the once-a-day goals; nothing is built for
    it (the driver reads ``nous.goals.pacing`` at each start)."""
    if not settings.goals_enabled or continuation_runner is None:
        return None
    from nous.goals import review_runs
    from nous.goals.chain import GoalChain, report_channel
    from nous.goals.driver import GoalDriver
    from nous.goals.modes import ModeSweeper
    from nous.goals.store import GoalStore
    from nous.goals.team import chain_limits
    from nous.goals.team_log import TeamLog
    from nous.goals.team_tools import extend_task
    from nous.goals.team_work import LostRuns, outputs_loader, task_loader

    tool_grants = None
    if settings.goal_tool_grants_enabled and runner is not None:
        from nous.goals.grants import GoalToolGrants

        commands = settings.goal_commands_enabled and dispatcher is not None
        tool_grants = GoalToolGrants(database, settings, commands=commands)
        tool_grants.hold_commands()  # until the driver's start has reconciled the goals' modes
        runner.set_goal_lift(tool_grants.lifts, tool_grants.note_used)
        if commands:
            from nous.goals import server_work

            _bind_goal_commands(tool_grants, runner)
            dispatcher.server_authorize = partial(server_work.authorize, database, settings)
    if dispatcher is not None:
        from nous.goals import assistance

        dispatcher.check_service = partial(assistance.check_service, database, settings)
    store = GoalStore(database, settings.agent_id, settings)
    continuation.set_goal_report_channel(report_channel)
    continuation.set_chain_limits(chain_limits)
    team_task.set_task_loader(
        task_loader(database, settings.agent_id, settings), extend=partial(extend_task, database, settings)
    )
    team_task.set_outputs_loader(outputs_loader(database, settings.agent_id))
    team_task.set_review_hooks(review_runs.hooks(database, settings))
    chain = GoalChain(database, settings, store, tool_grants=tool_grants, heart=heart, api_client=api_client, dispatcher=dispatcher)
    if runner is not None:
        runner.set_team_outward_check(chain.outward_refusal)
        runner.set_team_delivery_check(chain.check_delivery)
    continuation_runner.set_goal_turns(chain.turn_context)
    continuation_runner.set_team_start(chain.start_task)
    goal_driver = GoalDriver(
        database,
        settings,
        heart,
        store,
        continuation_runner,
        tool_grants=tool_grants,
        modes=ModeSweeper(database, settings, store),
        lost_runs=LostRuns(database, settings.agent_id, settings, heart),
        team_log=TeamLog(database, settings.agent_id, settings),
    )
    continuation_runner.set_goals(goal_driver)
    if bus is not None:
        bus.on("intention.arrival_decided", goal_driver.team_log.on_arrival)
    from nous.goals.pacing import zone

    pacing_zone = zone(settings)  # goal pacing: None while NOUS_GOALS_PACING_ENABLED is off
    if pacing_zone is not None:
        logger.info("Goal pacing: once-a-day goals keep the days and times of %s", pacing_zone.key)
    return goal_driver


def _build_report_judge(settings: Settings, api_client: Any) -> Any | None:
    """F118: with ``NOUS_OUTSIDE_JUDGE_REPORTS_ENABLED``, the built-in judge of finished task reports over
    ``api_client`` (the first judge's name and model, the report instructions), for the first judge's service; None
    otherwise. The second judge grades decisions only (``nous.judge.service.SECOND_JUDGE_GRADES_REPORTS``)."""
    if not settings.outside_judge_reports_enabled:
        return None
    from nous.judge.model_judge import make_background_model_report_judge

    logger.info("F118: finished task reports are judged too, by the first judge, with an hourly sweep")
    return make_background_model_report_judge(settings, api_client)


def _build_outside_judge(settings: Settings, *, database: Any, api_client: Any) -> Any | None:
    """F118: with ``NOUS_OUTSIDE_JUDGE_MODE=shadow``, register the built-in judge (a closure over ``api_client``) and
    build the one outside judge service; the caller starts it and installs it with ``nous.judge.set_current``. Off:
    None, and nothing of the judge beyond its accessor is imported."""
    if settings.outside_judge_mode != "shadow":
        return None
    from nous.judge.model_judge import NAME, register_background_model_judge
    from nous.judge.service import OutsideJudge
    from nous.judge.slot import PROVIDERS

    register_background_model_judge(api_client)
    judge = PROVIDERS[NAME](settings)
    if judge is None:
        return None
    return OutsideJudge(database, settings, judge, report_judge=_build_report_judge(settings, api_client))


def _build_second_judge(settings: Settings, *, database: Any) -> Any | None:
    """F118: register the second judge (``NOUS_OUTSIDE_JUDGE_SECOND=jev``) and build its own service, with the
    judge's timeout and its daily limit, and its own hourly pass of decisions when NOUS_OUTSIDE_JUDGE_REPORTS_ENABLED
    is on; the caller starts it. None, with one WARNING, when ``TYPESAFE_API_KEY`` is empty. Its key and model are read
    by the provider (``jev_judge.make_jev_judge``), its limit here."""
    from nous.judge.jev_judge import NAME, TIMEOUT_SECONDS, register_jev_judge
    from nous.judge.service import OutsideJudge, call_bound
    from nous.judge.slot import PROVIDERS

    register_jev_judge()
    judge = PROVIDERS[NAME](settings)
    if judge is None:
        logger.warning(
            "F118: NOUS_OUTSIDE_JUDGE_SECOND is jev but TYPESAFE_API_KEY is empty; the first judge runs alone"
        )
        return None
    return OutsideJudge(
        database,
        settings,
        judge,
        timeout_seconds=TIMEOUT_SECONDS,
        daily_calls=settings.outside_judge_daily_calls,
        sweep=bool(settings.outside_judge_reports_enabled),
        close_timeout=call_bound(TIMEOUT_SECONDS),  # at shutdown a request it has sent ends with its row
    )


async def _start_second_judge(settings: Settings, primary: Any, *, database: Any) -> Any:
    """F118: with a second judge chosen, build and start it beside the running ``primary`` and return both as one
    ``JudgeSet``; otherwise ``primary`` itself. Fails open: any error is one WARNING with the exception's class name,
    a second service already built is closed, and ``primary`` is returned alone."""
    if settings.outside_judge_second != "jev":
        return primary
    second = None
    try:
        second = _build_second_judge(settings, database=database)
        if second is None:
            return primary
        second.start()
        from nous.judge.service import JudgeSet

        both = JudgeSet(primary, second)
        logger.info(
            "F118: a second judge runs in shadow beside the first (%s, model %s, at most %d calls a day)",
            second.judge.name,
            second.judge.model,
            settings.outside_judge_daily_calls,
        )
        return both
    except Exception as exc:
        logger.warning("F118: the second judge did not start (%s); the first judge runs alone", type(exc).__name__)
        if second is not None:
            try:
                await second.close(timeout=0)
            except Exception as close_exc:
                logger.debug("F118: closing the second judge that did not start failed (%s)", type(close_exc).__name__)
        return primary


async def _start_outside_judge(settings: Settings, *, database: Any, api_client: Any) -> Any | None:
    """F118: build the outside judge (``_build_outside_judge``), start its worker, add the second judge when one is
    chosen (``_start_second_judge``, which fails on its own), install the result with ``nous.judge.set_current`` and
    log its model; the running service, or None. Fails open: any error is one WARNING
    with the exception's class name, a service already built is closed, nothing is installed, and start-up goes on."""
    from nous import judge as judge_slot

    service = None
    try:
        service = _build_outside_judge(settings, database=database, api_client=api_client)
        if service is None:
            return None
        service.start()
        if settings.outside_judge_settings_enabled:
            # F118 PR 3: the second judge is the dashboard settings' (_start_second_settings), not the environment's.
            from nous.judge.service import JudgeSet

            service = JudgeSet(service, None)
        else:
            service = await _start_second_judge(settings, service, database=database)
        judge_slot.set_current(service)
        model = getattr(service.judge, "model", None)
        logger.info(
            "F118: the outside judge runs in shadow (model %s, at most %d calls a day)",
            model if isinstance(model, str) else "not named",
            settings.outside_judge_daily_calls,
        )
        return service
    except Exception as exc:
        logger.warning("F118: the outside judge did not start (%s); running without it", type(exc).__name__)
        if judge_slot.current() is service:
            judge_slot.set_current(None)
        if service is not None:
            try:
                await service.close(timeout=0)
            except Exception as close_exc:
                logger.debug("F118: closing the judge that did not start failed (%s)", type(close_exc).__name__)
        return None


async def _start_second_settings(settings: Settings, outside_judge: Any, *, database: Any) -> Any | None:
    """F118 PR 3: with ``NOUS_OUTSIDE_JUDGE_SETTINGS_ENABLED`` on, the manager of the second judge's dashboard
    settings, loaded: in shadow it runs the second judge the stored values and the server's ask for, in the running
    ``JudgeSet``; with the mode off it holds no judge (the card can only remove a stored key). Off: None, and nothing
    of it is imported. Fails open: any error is one WARNING with the class name, the manager is closed, a second judge
    it started is closed, and the first judge runs alone (the card's routes then answer 503)."""
    if not settings.outside_judge_settings_enabled:
        return None
    from nous.judge.service import JudgeSet

    judges = outside_judge if isinstance(outside_judge, JudgeSet) else None
    if settings.outside_judge_mode == "shadow" and judges is None:
        logger.warning("F118: the outside judge is not running, so the second judge's settings are not available")
        return None
    manager = None
    try:
        from nous.judge.second_settings import SecondJudgeManager

        manager = SecondJudgeManager(database, settings, judges)
        await manager.load()
        return manager
    except Exception as exc:
        logger.warning(
            "F118: the second judge's settings did not start (%s); the first judge runs alone", type(exc).__name__
        )
        if manager is not None:
            try:
                await manager.close()
            except Exception as close_exc:
                logger.debug("F118: closing the settings manager failed (%s)", type(close_exc).__name__)
        second = judges.replace_second(None) if judges is not None else None
        if second is not None:
            try:
                await second.close(timeout=0)
            except Exception as close_exc:
                logger.debug("F118: closing the second judge failed (%s)", type(close_exc).__name__)
        return None


async def _resume_owner_chat(heart: Any, session_monitor: Any | None) -> None:
    """F127: what the process before left open in the owner's chat: replies still running are closed as interrupted,
    and sessions whose episode is open go to the session monitor, which ends them on the normal path. A failure is
    logged and never stops the start; the sleep's recovery then finds those sessions."""
    try:
        async with asyncio.timeout(30):
            replies = await heart.chat_transcript.settle()
            sessions = await heart.chat_transcript.open_sessions() if session_monitor is not None else []
        now = datetime.now(UTC)
        for session_id, last in sessions:
            session_monitor.resume(session_id, heart.agent_id, max((now - last).total_seconds(), 0.0))
        if replies or sessions:
            logger.info("F127: %d reply(ies) cut off by the restart, %d open session(s)", replies, len(sessions))
    except Exception as exc:
        logger.warning("F127: the owner's chat was not taken up again (%s)", type(exc).__name__)


async def _load_autonomy(settings: Settings, database: Any) -> Any | None:
    """F115: with ``NOUS_AUTONOMY_SETTINGS_ENABLED`` on, the one autonomy store: built from ``settings`` (it keeps
    the host's values) and loaded (the owner's stored limits applied in place, the tool guard installed with
    ``NOUS_TOOL_GUARD_ENABLED``). Called before any component reads a limit. Off: None, and nothing is read; a host
    ceiling or locked tool set without the setting it needs does nothing, and one warning says so."""
    if not settings.autonomy_settings_enabled:
        if settings.autonomy_ceilings.strip() or settings.autonomy_locked_tools.strip():
            logger.warning(
                "NOUS_AUTONOMY_CEILINGS and NOUS_AUTONOMY_LOCKED_TOOLS do nothing while NOUS_AUTONOMY_SETTINGS_ENABLED "
                "is off"
            )
        return None
    if settings.autonomy_locked_tools.strip() and not settings.tool_guard_enabled:
        logger.warning("NOUS_AUTONOMY_LOCKED_TOOLS does nothing while NOUS_TOOL_GUARD_ENABLED is off")
    from nous.autonomy.store import AutonomyStore
    from nous.runtime_config import RuntimeConfig

    store = AutonomyStore(database, settings)
    RuntimeConfig.get().store = store  # it holds the four keys once loaded (RuntimeConfig.store_owns)
    await store.load()
    return store


def _hook_check_intervals(store: Any, registry: Any) -> None:
    """Phase 1b: a check interval the store sets (a save, a reset, a later load) reaches the running check, which copied
    it when it was built."""
    from nous.heartbeat.registry import CHECK_INTERVALS, push_interval

    for field in CHECK_INTERVALS:
        store.on_apply(field, lambda _settings, _old, new, field=field: push_interval(registry, field, new))


async def create_components(settings: Settings) -> dict:
    """Initialize all components in dependency order.

    Returns dict with all components for lifespan storage.

    1. Database - connection pool
    2. Search provider, with text-only retrieval until a model is configured
    3. Brain - decision intelligence
    4. Heart - memory system (owns_embeddings=False per F4)
    5. CognitiveLayer - orchestrator
    6. AgentRunner - LLM integration
    """
    register_shared_settings(settings)  # readers not handed it (search resolvers, DAG validators) take it from here
    _warn_on_f098_flags(settings)
    _gate_continuation_flag(settings)  # before any component reads the flag
    # Passive undo journal: installed before anything can mutate a file,
    # schedule, check or runtime setting (nous/undo_journal.py).
    from nous import undo_journal

    if undo_journal.configure(settings) is not None:
        logger.info("Undo journal: recording before-state snapshots under %s", undo_journal.get_journal().root)
    database = Database(settings, lock_timeout_seconds=settings.db_lock_timeout_seconds)
    await database.connect()  # F1: connect() not initialize()
    await run_migrations(database.engine)  # Apply pending SQL migrations
    await _rollback_continuation(settings, database)

    # Load runtime config overrides from DB (must be after migrations)
    from nous.runtime_config import RuntimeConfig

    runtime_cfg = RuntimeConfig.get()
    async with database.session() as cfg_session:
        await runtime_cfg.load_from_db(cfg_session, settings.agent_id)
    # F115: the owner's limits are applied here, before any component reads one.
    autonomy = await _load_autonomy(settings, database)
    from nous.llm.directory import Directory

    providers = Directory(settings, database)
    await providers.load()
    if not providers.profile.available(settings.model, providers.claude):
        logger.warning("Choose an available chat model in Models before starting a conversation")
    from nous.heart.owner_updates import OwnerUpdates

    owner_updates = OwnerUpdates(database, settings)

    search = Rebuild(providers)
    embedding_provider = await search.load()

    # F108: the agent work view's recording. work_view_writer is the ONE bounded writer every work-view recorder
    # shares (the model-call recorder here, the tool-call recorder once the runner exists), so recording holds at most
    # 4 pool connections in all and never blocks a turn. The model-call recorder is built before the first model call
    # (the identity seed below already embeds) and handed to every hook: both Anthropic clients (create_client), the
    # embedder, the browser task loop and the reranker. The last two are module-level, so per process.
    work_view_writer = None
    model_call_recorder = None
    text_store = None
    if settings.tool_call_log_enabled or settings.model_call_log_enabled:
        from nous.observability.recording import BoundedWriter

        work_view_writer = BoundedWriter("work_view", concurrency=4, timeout_s=30.0, max_pending=500)
    if settings.model_call_log_enabled:
        from nous.browser import loop as browser_loop
        from nous.heart import reranker
        from nous.observability.model_calls import ModelCallRecorder

        # The text (prompt and response blocks) goes through the same writer, with its own pending cap.
        if settings.model_call_text_enabled:
            from nous.observability.model_call_text import TextStore

            text_store = TextStore(work_view_writer, database, settings.agent_id, settings)
        model_call_recorder = ModelCallRecorder(
            work_view_writer, database, settings.agent_id, settings, text_store=text_store
        )
        if embedding_provider is not None:
            embedding_provider.set_recorder(model_call_recorder)
        browser_loop.set_recorder(model_call_recorder)
        reranker.set_recorder(model_call_recorder)
        logger.info(
            "F108: model-call recorder wired (retention %d days; text %s)",
            settings.model_call_retention_days,
            f"on, retention {settings.model_call_text_retention_days} days" if text_store is not None else "off",
        )
    elif settings.model_call_text_enabled:
        logger.warning(
            "F108: NOUS_MODEL_CALL_TEXT_ENABLED is on but NOUS_MODEL_CALL_LOG_ENABLED is off: the text hangs off the "
            "model-call row, so no model-call text is recorded"
        )

    brain = Brain(database, settings, embedding_provider)
    heart = Heart(database, settings, embedding_provider, owns_embeddings=False)  # F4

    # F023: Admission LLM client — wired after api_client is created (below)

    # 006: Create EventBus (only if enabled)
    bus = None
    handler_http = None
    session_monitor = None
    decision_reviewer = None
    strategy_card_distiller = None
    if settings.event_bus_enabled:
        bus = EventBus()
        heart.result_inbox.set_bus(bus)  # F099: intention.result_ready, from every writer

        # DB persistence adapter (P0-1 fix: correct signature — no agent_id/session_id kwargs)
        # 007.4: Pass event.session_id to populate ORM column
        async def persist_to_db(event: Event) -> None:
            data = {**event.data}
            await brain.emit_event(
                event.type,
                data,
                session_id=event.session_id,
                event_id=event.event_id,
                trace_id=event.trace_id,
                caused_by=event.caused_by,
            )

        bus.set_db_persister(persist_to_db)

    # P0-2/P0-3 fix: preserve identity_prompt, pass bus as keyword arg
    # 008: Initialize IdentityManager
    from nous.identity.manager import IdentityManager

    identity_manager = IdentityManager(database, settings.agent_id)

    # 008: Auto-seed from existing facts on upgrade (review fix P2-2)
    try:
        async with database.session() as _seed_session:
            seeded = await identity_manager.auto_seed_from_facts(heart, _seed_session)
            if seeded:
                await _seed_session.commit()
                logger.info("Auto-seeded identity from existing facts")
    except Exception:
        logger.warning("Identity auto-seed check failed (non-fatal)")

    # Create shared API client for all LLM calls (handlers + runner + admission + critic)
    from nous.api.anthropic_client import create_client

    api_client = create_client(settings, recorder=model_call_recorder)
    if settings.goals_enabled:
        from nous.goals import server_work

        api_client.goal_model_allowed = partial(server_work.model_allowed, database, settings)
    await api_client.start()

    # F050: wire QueryExpander into Heart (only if flag enabled).
    # Without this wiring NOUS_QUERY_EXPANSION_ENABLED=true is a no-op
    # because heart._query_expander stays None. Construct here so the
    # OAT-capable shared api_client is reused (single auth path).
    if settings.query_expansion_enabled:
        from nous.heart.query_expansion import QueryExpander

        query_expander = QueryExpander(
            llm=api_client,
            settings=settings,
            db=database,
            model=settings.query_expansion_model,
        )
        heart.set_query_expander(query_expander)
        logger.info(
            "F050: QueryExpander wired (model=%s, max_variants=%d, timeout=%.1fs)",
            settings.query_expansion_model,
            settings.query_expansion_max_variants,
            settings.query_expansion_timeout_seconds,
        )

    # F055: Cross-Turn Residual Activation. Default-off; flag-gated.
    if settings.residual_activation_enabled:
        from nous.heart.residual_activation import ResidualActivator

        residual_activator = ResidualActivator(
            settings=settings,
            wm=heart.working_memory,
            db=database,
        )
        heart.set_residual_activator(residual_activator)
        logger.info(
            "F055: ResidualActivator wired (decay_mode=%s, decay=%.2f, top_k=%d, boost_weight=%.2f)",
            settings.residual_decay_mode,
            settings.residual_decay_per_turn,
            settings.residual_top_k_carried,
            settings.residual_boost_weight,
        )

    # F024: Critic Agent (uses shared api_client)
    critic = None
    if settings.critic_enabled:
        from nous.cognitive.critic import CriticAgent

        critic = CriticAgent(settings, procedure_manager=heart.procedures)
        critic.set_api_client(api_client)
        logger.info("F024: CriticAgent wired (mode=%s, model=%s)", settings.critic_mode, settings.critic_model)

    # F024 Phase 3b: Rubric manager
    rubric_manager = None
    if settings.rubric_enabled:
        from nous.cognitive.rubric import RubricManager

        rubric_manager = RubricManager(db=database, agent_id=settings.agent_id)
        # Seed v1.0.0 if no active rubric exists
        existing = await rubric_manager.get_active()
        if not existing:
            try:
                await rubric_manager.seed_v1()
                logger.info("F024-3b: Seeded initial rubric v1.0.0")
            except Exception as e:
                # Race condition: another process seeded first — that's fine
                if "unique" in str(e).lower() or "integrity" in str(e).lower():
                    logger.debug("F024-3b: Rubric v1 already seeded by another process")
                else:
                    raise

    cognitive = CognitiveLayer(
        brain,
        heart,
        settings,
        settings.identity_prompt,
        bus=bus,
        identity_manager=identity_manager,
        critic=critic,
    )

    # §2: wire EpistemicClassifier into the cognitive layer (flag-gated).
    # Reuses the OAT-capable shared api_client (single auth path — same
    # rationale as F050's QueryExpander wiring above).
    if settings.epistemic_gate_enabled:
        from nous.cognitive.epistemic import EpistemicClassifier

        epistemic_classifier = EpistemicClassifier(
            llm=api_client,
            settings=settings,
            model=settings.epistemic_gate_model,
        )
        cognitive.set_epistemic_classifier(epistemic_classifier)
        logger.info(
            "§2: EpistemicClassifier wired (model=%s, timeout=%.1fs, budget=%d/hr)",
            settings.epistemic_gate_model,
            settings.epistemic_gate_timeout_seconds,
            settings.epistemic_gate_max_per_hour,
        )

    # F023: Wire admission LLM client using shared api_client
    if heart.facts._admission_controller is not None:
        from nous.heart.admission import AdmissionLLMClient

        heart.facts._admission_controller.llm_client = AdmissionLLMClient(
            api_client=api_client,
        )

    # F027: Wire supersession classifier LLM client
    heart.facts.set_llm_client(api_client, model=settings.contradiction_model)
    from nous.heart.dreaming import Dreaming

    heart.dreaming = Dreaming(database, settings, embedding_provider, api_client)

    # F075 L3: Wire the date-window parser (reuses the shared api_client)
    from nous.heart.date_window import DateWindowParser

    heart.date_window_parser = DateWindowParser(api_client, settings)

    # F047: Wire actionability classifier + schedule backfill for NULL rows
    if settings.actionability_enabled:
        from nous.heart.actionability import ActionabilityClassifier

        actionability_classifier = ActionabilityClassifier(
            llm=api_client if settings.actionability_llm_enabled else None,
            model=settings.actionability_model,
            default_when_unknown=settings.actionability_default,
        )
        heart.facts._actionability_classifier = actionability_classifier

        if settings.actionability_backfill_on_startup:
            import asyncio as _asyncio

            from nous.handlers.actionability_backfill import (
                ActionabilityBackfillHandler,
                run_backfill_with_supervision,
            )

            backfill_handler = ActionabilityBackfillHandler(
                db=database,
                classifier=actionability_classifier,
                agent_id=settings.agent_id,
                token_budget=settings.actionability_backfill_token_budget,
            )
            # Fire-and-forget; wrapper logs and re-raises CancelledError so
            # exceptions don't vanish into asyncio's void.
            _asyncio.create_task(run_backfill_with_supervision(backfill_handler))

    rubric_evolver = None

    # 006: Register handlers on bus (after cognitive exists for monitor)
    if bus is not None:
        # httpx client for non-LLM HTTP calls (GitHub API, Telegram notifications)
        handler_http = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10, read=60, write=10, pool=10),
        )

        # F022: Create GraphLinker (shared between episode and fact linking)
        graph_linker = None
        try:
            from nous.brain.graph_linker import GraphLinker

            if settings.cross_type_linking_enabled or settings.episode_summary_enabled:
                graph_linker = GraphLinker(
                    db=database,
                    embedder=embedding_provider,
                    settings=settings,
                    agent_id=settings.agent_id,
                )
        except ImportError:
            logger.debug("GraphLinker not available yet")

        # Initialize before the conditional so downstream wiring (F060
        # sleep handler, etc.) can read it unconditionally even when the
        # summarizer is disabled or the import fails.
        episode_summarizer = None
        try:
            from nous.handlers.episode_summarizer import EpisodeSummarizer

            if settings.episode_summary_enabled:
                episode_summarizer = EpisodeSummarizer(
                    heart, brain, settings, bus, api_client, graph_linker=graph_linker
                )
                # F040: Inject embedder for episode↔episode semantic linking
                if embedding_provider is not None:
                    episode_summarizer._embedder = embedding_provider
        except ImportError:
            logger.debug("EpisodeSummarizer not available yet")

        try:
            from nous.handlers.fact_extractor import FactExtractor

            if settings.fact_extraction_enabled:
                FactExtractor(heart, settings, bus, api_client, graph_linker=graph_linker)
        except ImportError:
            logger.debug("FactExtractor not available yet")

        # F024 Phase 3b: Outcome signal detection
        try:
            from nous.handlers.outcome_detector import OutcomeDetector

            if settings.rubric_outcome_detection_enabled:
                OutcomeDetector(
                    db=database,
                    settings=settings,
                    bus=bus,
                    llm_client=api_client,
                    agent_id=settings.agent_id,
                )
        except ImportError:
            logger.debug("OutcomeDetector not available yet")

        # F039: Correction learning pipeline
        try:
            from nous.handlers.correction_extractor import CorrectionExtractor

            if settings.correction_extraction_enabled:
                CorrectionExtractor(
                    db=database,
                    settings=settings,
                    bus=bus,
                    llm_client=api_client,
                    heart=heart,
                    agent_id=settings.agent_id,
                )
        except ImportError:
            logger.debug("CorrectionExtractor not available yet")

        # F024 Phase 3b: Rubric evolver (triggered via REST or sleep handler)
        rubric_evolver = None
        try:
            if rubric_manager:
                from nous.handlers.rubric_evolver import RubricEvolver

                rubric_evolver = RubricEvolver(
                    rubric_manager=rubric_manager,
                    db=database,
                    settings=settings,
                    agent_id=settings.agent_id,
                )
        except ImportError:
            logger.debug("RubricEvolver not available yet")

        # Wire bus into brain so review events fire whenever the bus is active,
        # independently of whether cross-type linking is enabled (finding #2).
        brain._bus = bus

        # F022 Phase 2: Wire fact->decision graph linking
        try:
            from nous.handlers.fact_graph_linker import FactGraphLinker

            if graph_linker is not None and settings.cross_type_linking_enabled:
                heart._bus = bus  # Inject bus for fact_learned emission
                FactGraphLinker(graph_linker, settings, bus)
                logger.debug("F022: FactGraphLinker wired — fact->decision linking enabled")
        except ImportError:
            logger.debug("FactGraphLinker not available yet")

        # F040: Wire graph densifier
        graph_densifier = None
        try:
            from nous.brain.graph_densifier import GraphDensifier

            if graph_linker is not None and settings.graph_backfill_enabled:
                graph_densifier = GraphDensifier(
                    db=database,
                    graph_linker=graph_linker,
                    embedder=embedding_provider,
                    settings=settings,
                    agent_id=settings.agent_id,
                )
                logger.debug("F040: GraphDensifier created")
        except ImportError:
            logger.debug("GraphDensifier not available yet")

        # F040: Wire decision reverse-linking
        try:
            from nous.handlers.decision_graph_linker import DecisionGraphLinker

            if graph_linker is not None and settings.cross_type_linking_enabled:
                DecisionGraphLinker(brain, graph_linker, embedding_provider, settings, bus)
                logger.debug("F040: DecisionGraphLinker wired")
        except ImportError:
            logger.debug("DecisionGraphLinker not available yet")

        # F040: Wire procedure graph linking
        try:
            from nous.handlers.procedure_graph_linker import ProcedureGraphLinker

            if graph_linker is not None and settings.cross_type_linking_enabled:
                ProcedureGraphLinker(graph_linker, embedding_provider, settings, bus)
                logger.debug("F040: ProcedureGraphLinker wired")
        except ImportError:
            logger.debug("ProcedureGraphLinker not available yet")

        try:
            from nous.handlers.knowledge_extractor import KnowledgeExtractor

            if settings.compaction_enabled:
                KnowledgeExtractor(heart, settings, bus, api_client)
        except ImportError:
            logger.debug("KnowledgeExtractor not available yet")

        try:
            from nous.handlers.session_monitor import SessionTimeoutMonitor

            session_monitor = SessionTimeoutMonitor(bus, settings, cognitive=cognitive, heart=heart)
        except ImportError:
            logger.debug("SessionTimeoutMonitor not available yet")

        sleep_handler = None
        try:
            from nous.handlers.sleep_handler import SleepHandler

            if settings.sleep_enabled:
                sleep_handler = SleepHandler(brain, heart, settings, bus, api_client)
        except ImportError:
            logger.debug("SleepHandler not available yet")

        # F024-3b: Wire rubric evolver into sleep handler
        if sleep_handler is not None and rubric_evolver is not None:
            sleep_handler._rubric_evolver = rubric_evolver

        # F040: Wire graph densifier into sleep handler
        if sleep_handler is not None and graph_densifier is not None:
            sleep_handler._graph_densifier = graph_densifier

        # Fault detector: wire process recorder into sleep handler (migration 077).
        if sleep_handler is not None and getattr(settings, "fault_detector_enabled", False):
            try:
                from nous.observability.process_recorder import ProcessRecorder

                sleep_handler._recorder = ProcessRecorder(database, settings.agent_id)
                logger.info("Fault detector: ProcessRecorder wired into SleepHandler")
            except Exception:
                logger.warning("Fault detector: ProcessRecorder wiring failed", exc_info=True)

        # F060: Wire episode summarizer into sleep handler so the abandoned-
        # episode recovery phase can re-summarize stuck-open sessions.
        if sleep_handler is not None and episode_summarizer is not None:
            sleep_handler._episode_summarizer = episode_summarizer

        # F012: Wire procedure learner into sleep handler + monitor
        procedure_learner = None
        if settings.procedure_learning_enabled:
            try:
                from nous.handlers.procedure_learner import ProcedureLearner

                procedure_learner = ProcedureLearner(
                    brain=brain,
                    heart=heart,
                    embeddings=embedding_provider,
                    settings=settings,
                    llm_client=api_client,
                )
                if sleep_handler is not None:
                    sleep_handler._procedure_learner = procedure_learner
                # Wire into monitor for pathway 3 (real-time recovery)
                if cognitive._monitor is not None:
                    cognitive._monitor._procedure_learner = procedure_learner
                logger.info("F012: ProcedureLearner wired into sleep handler + monitor")
            except ImportError:
                logger.debug("ProcedureLearner not available yet")

        # Job lessons: learn from the bad runs of recurring background jobs (needs the learner and sleep)
        if settings.job_lessons_enabled:
            if procedure_learner is not None and sleep_handler is not None:
                from nous.handlers.job_lessons import JobLessonLearner

                sleep_handler._job_lessons = JobLessonLearner(learner=procedure_learner, heart=heart, settings=settings)
                logger.info("Job lessons: JobLessonLearner wired into sleep handler")
            else:
                logger.warning("NOUS_JOB_LESSONS_ENABLED needs procedure learning and sleep: job lessons stay off")

        # Job fixes: start one fix attempt for a recurring job that keeps failing (needs sleep and an LLM client)
        if settings.job_fixes_enabled:
            if sleep_handler is not None:
                from nous.handlers.job_fixes import JobFixer

                sleep_handler._job_fixer = JobFixer(heart=heart, settings=settings, llm_client=api_client)
                logger.info("Job fixes: JobFixer wired into sleep handler")
                if not continuation.enabled(settings) or continuation.owner_channel(settings, None) is None:
                    logger.warning(
                        "NOUS_JOB_FIXES_ENABLED needs intentions, continuation and an owner chat: "
                        "check-and-fix is skipped until they are on"
                    )
            else:
                logger.warning("NOUS_JOB_FIXES_ENABLED needs sleep: job fixes stay off")

        # Tool notes: a sleep step turns repeated tool mistakes into capped notes (needs sleep and the tool-call log)
        if settings.tool_notes_enabled:
            if sleep_handler is not None:
                from nous.handlers.tool_notes import ToolNotesReview

                sleep_handler._tool_notes = ToolNotesReview(heart.db, heart, settings, api_client)
                logger.info("Tool notes: ToolNotesReview wired into sleep handler")
                if not settings.tool_call_log_enabled:
                    logger.warning("NOUS_TOOL_NOTES_ENABLED needs NOUS_TOOL_CALL_LOG_ENABLED: tool notes stay idle")
            else:
                logger.warning("NOUS_TOOL_NOTES_ENABLED needs sleep: tool notes stay off")
        # The "Tool notes" procedure follows the flag and the notes at startup too, so turning the flag off retires it
        # at once and turning it on shows existing notes before the first sleep. Best effort: a failure is logged.
        try:
            from nous.handlers.tool_notes import ToolNoteStore, sync_procedure

            await sync_procedure(
                heart,
                ToolNoteStore(heart.db, heart.agent_id),
                settings.tool_notes_enabled and settings.tool_call_log_enabled,
            )
        except Exception as exc:
            logger.warning("Tool notes: procedure sync at startup failed (%s)", type(exc).__name__)

        # Profile card: a sleep phase rewrites the bounded profile card from the tier-1 facts (needs sleep)
        if settings.profile_card_writer_enabled:
            if sleep_handler is not None:
                from nous.heart.profile_card import ProfileCardWriter

                sleep_handler._profile_card_writer = ProfileCardWriter(database, settings, api_client)
                logger.info("Profile card: ProfileCardWriter wired into sleep handler")
            else:
                logger.warning("NOUS_PROFILE_CARD_WRITER_ENABLED needs sleep: the profile card writer stays off")

        # Entity profiles (F119): the last sleep phase writes per-entity profiles, in shadow (needs sleep)
        if settings.entity_profile_writer_enabled:
            if sleep_handler is not None:
                from nous.heart.entity_profile import EntityProfileWriter

                sleep_handler._entity_profile_writer = EntityProfileWriter(database, settings, api_client)
                logger.info("Entity profiles: EntityProfileWriter wired into sleep handler")
            else:
                logger.warning("NOUS_ENTITY_PROFILE_WRITER_ENABLED needs sleep: the entity profile writer stays off")

        try:
            from nous.handlers.decision_reviewer import DecisionReviewer

            if settings.decision_review_enabled:
                decision_reviewer = DecisionReviewer(brain, settings, bus, handler_http)
            else:
                decision_reviewer = None
        except ImportError:
            decision_reviewer = None
            logger.debug("DecisionReviewer not available yet")

        # Reasoning Maps L1: strategy card distillation
        try:
            from nous.handlers.strategy_card_distiller import StrategyCardDistiller

            strategy_card_distiller = StrategyCardDistiller(
                brain=brain,
                heart=heart,
                settings=settings,
                bus=bus,
                llm_client=api_client,
                graph_linker=graph_linker,
            )
        except ImportError:
            strategy_card_distiller = None
            logger.debug("StrategyCardDistiller not available yet")

        # F020: Clean up tool cache on session end
        from nous.api.tool_cache import cleanup_session_cache

        async def _on_session_ended_cleanup_cache(event):
            sid = getattr(event, "session_id", None) or (event.get("session_id") if isinstance(event, dict) else None)
            if sid:
                try:
                    async with database.session() as db_sess:
                        count = await cleanup_session_cache(db_sess, sid)
                        if count:
                            logger.debug("Cleaned %d cache entries for session %s", count, sid)
                except Exception:
                    logger.warning("Failed to cleanup tool cache", exc_info=True)

        bus.on("session_ended", _on_session_ended_cleanup_cache)

        # Start bus + monitor
        await bus.start()
        if session_monitor:
            await session_monitor.start()
        if decision_reviewer:
            await decision_reviewer.start()

    # Warn when strategy card distillation is configured but will never run
    # because the event bus (which delivers decision_reviewed events) is off.
    if getattr(settings, "strategy_cards_enabled", False) and bus is None:
        logger.warning(
            "NOUS_STRATEGY_CARDS_ENABLED=true but NOUS_EVENT_BUS_ENABLED=false: "
            "strategy card distillation requires the event bus to receive "
            "decision_reviewed events. No cards will be distilled this session."
        )

    # Exact-day dates work only under W and temporal extraction: say so at start (the switch applies after a restart).
    if settings.temporal_exact_day_dates_enabled and not exact_day_dates_on(settings):
        logger.warning(
            "NOUS_TEMPORAL_EXACT_DAY_DATES_ENABLED does nothing while NOUS_TEMPORAL_INTERVALS_ENABLED or "
            "NOUS_TEMPORAL_EXTRACTION_ENABLED is off"
        )

    # F039: Wire LLM client into monitor for inline correction detection
    # (outside bus guard — inline corrections work independently of event bus)
    if settings.correction_extraction_enabled and cognitive._monitor is not None:
        cognitive._monitor._llm_client = api_client

    # F011: Bootstrap local skills (one-time, only if DB has no skills)
    try:
        from nous.skills.bootstrap import bootstrap_local_skills, reactivate_skills, sync_builtin_skills

        await bootstrap_local_skills(settings.workspace_dir, heart)
        await reactivate_skills(heart)
        # F110: the builtin skills follow NOUS_SPEC_SKILL_ENABLED; after reactivate_skills, so off stays off.
        await sync_builtin_skills(heart, settings.spec_skill_enabled)
    except Exception as exc:
        # WARNING: a raise here also skips the builtin-skill sync, so NOUS_SPEC_SKILL_ENABLED=false retires nothing.
        logger.warning("Skill bootstrap skipped or failed (non-fatal): %s", type(exc).__name__)

    # Create tool dispatcher and register all tools
    dispatcher = ToolDispatcher(
        tool_schema_cache_enabled=settings.tool_schema_cache_enabled,
        stable_tool_set_enabled=settings.stable_tool_set_enabled,
        arg_salvage_enabled=settings.tool_arg_salvage_enabled,
        allowlist=settings.tool_allowlist,
    )
    from nous.observability.action_checks import ActionWatch

    dispatcher.action_watch = ActionWatch(database, settings)
    # F108 Phase 3: the tool-notes review shows the model how each offered tool is called. The review was built
    # before the dispatcher, so it gets the definitions here; they are read at review time, after every register.
    if getattr(sleep_handler, "_tool_notes", None) is not None:
        sleep_handler._tool_notes.set_tool_definitions(dispatcher.tool_definitions)
    register_nous_tools(dispatcher, brain, heart, settings=settings)
    # F111: the obligation ledger. The commit tool is always registered; the promise gate is wired on the runner below.
    from nous.brain.commitments import CommitmentStore

    commitment_store = CommitmentStore(database, settings.agent_id)
    register_commit_tool(dispatcher, commitment_store, settings=settings)
    register_builtin_tools(dispatcher, settings, api_client)  # api_client: read_file's question about a file

    # Web tools httpx client (separate from runner — no API auth headers)
    web_http = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10, read=30, write=10, pool=10),
        limits=httpx.Limits(max_connections=5, max_keepalive_connections=2),
    )
    # F033: Multi-tier search router
    from nous.api.search_providers import BraveProvider, ExaProvider, TavilyProvider
    from nous.api.search_router import SearchRouter

    search_router = SearchRouter(
        tavily=TavilyProvider(api_key=settings.tavily_api_key),
        exa=ExaProvider(api_key=settings.exa_api_key),
        brave=BraveProvider(api_key=settings.brave_search_api_key),
        mode=settings.search_provider,
    )
    register_web_tools(dispatcher, settings, web_http, router=search_router, bus=bus)

    # F125: the tools of the separate box, where its socket is mounted. Offered only to a team member's run.
    from nous.api.box_tools import register_box_tools

    box_tools = register_box_tools(dispatcher, settings, database, bus=bus)
    if box_tools is not None:
        logger.info("The tools of the separate box are registered (box_run, box_keep)")
    # F124: a file of a task's folder of the goal, and a skill. Offered only to a team member's run.
    from nous.goals.team_work import register_goal_file_tool, register_skill_tool

    register_goal_file_tool(dispatcher, settings, database)
    register_skill_tool(dispatcher, settings, database)

    from nous.integrations.sandbox_services import SandboxServices
    from nous.integrations.service_credentials import ServiceCredentialStore

    async def request_service_output(descriptor, key, text):
        from nous.integrations.service_request import request_output
        from nous.security.guarded_http import public_service_client

        return await request_output(descriptor, key, text, client_factory=public_service_client)

    service_store = ServiceCredentialStore(database, settings)
    dispatcher.command_keys = service_store.commands
    if settings.mcp_client_key_file:
        await dispatcher.command_keys.listing()
    if box_tools is not None:
        box_tools.relay_store = service_store
        team_task.set_relay_credentials(service_store.list_relay_credentials)
    sandbox_services = SandboxServices(dispatcher, service_store, box_tools, request_service_output)
    await sandbox_services.reload()

    # Owner chat can keep a file without a bot. Every other turn still needs Telegram.
    from nous.api.telegram_tools import register_telegram_tools

    register_telegram_tools(dispatcher, settings, web_http)

    # F078.1: Register guarded send_email tool (gated on SMTP login user).
    # Additive — the agent-authored bash+smtplib path stays available (BC).
    if settings.email_user:
        from nous.api.email_tools import register_email_tools
        from nous.api.read_email import register_read_email

        register_email_tools(dispatcher, settings)
        register_read_email(dispatcher, settings)
        logger.info("Guarded email tool registered (send_email)")

    # F100: isolated browser-use loop (ships off)
    if settings.browser_task_enabled:
        from nous.browser.tools import register_browser_tools

        register_browser_tools(dispatcher, settings, bus=bus)
        logger.info("Browser task tool registered (browser_task, model %s)", settings.browser_task_model)

    # F020: Register cache_retrieve tool
    from nous.api.tools import register_cache_retrieve_tool

    register_cache_retrieve_tool(dispatcher, database.session_factory)

    # db_query: read-only SQL as its own database login, offered only with NOUS_READER_DB_PASSWORD and a login
    # that passes the reader check. It never blocks start-up.
    try:
        from nous.api.db_query import register_db_query_tool

        await register_db_query_tool(dispatcher, settings)
    except Exception:
        logger.exception("db_query registration failed; the tool is not offered")

    # 008: Register identity tools (gated by "initiation" frame)
    from nous.identity.tools import register_identity_tools

    register_identity_tools(dispatcher, identity_manager)

    runner = AgentRunner(cognitive, brain, heart, settings)
    runner.set_dispatcher(dispatcher)
    # F111 PR B1: stage 2 runs in the background on the rows the gate writes, through the client the other
    # background classifiers use (Anthropic only). Off: no scheduler, no call.
    promise_classifier = None
    if settings.promise_gate_classifier_enabled:
        from nous.cognitive.promise_classifier import ClassifierScheduler

        promise_classifier = ClassifierScheduler(commitment_store, settings, api_client)
        runner.set_promise_classifier(promise_classifier)
        logger.info("F111: stage-2 promise classifier on (model %s)", settings.promise_gate_classifier_model)
    promise_gate_on = settings.promise_gate_enabled and settings.promise_gate_mode != "off"
    if promise_gate_on:
        from nous.cognitive.promise_gate import PromiseGate

        runner.set_promise_gate(PromiseGate(commitment_store, settings, classifier=promise_classifier))
    # F118: in shadow, the outside judge's queue and worker, through the client the other background calls use.
    # resolve_decisions hands it each decision it resolved as success, partial or failure; nothing reads its verdicts
    # but GET /dashboard/outside-judge. Off: nothing is built. A failure to start leaves the process without it.
    outside_judge = await _start_outside_judge(settings, database=database, api_client=api_client)
    # F118 PR 3: with NOUS_OUTSIDE_JUDGE_SETTINGS_ENABLED on, the second judge's dashboard settings, which start the
    # second judge they ask for. Off: None, and the environment's second judge (above) is the one.
    judge_second = await _start_second_settings(settings, outside_judge, database=database)
    runner.set_api_client(api_client)
    await runner.start()

    # Harness Phase 1b: durable execution ledger (nous_system.execution_ledger,
    # migration 074) for side-effecting tool calls. Wired here, before the
    # subtask pool and heartbeat exist, so the startup sweep cannot race a live
    # dispatch; runner.fork() shares the store with the heartbeat runner.
    ledger_store = None
    execution_ledger_task = None
    if settings.execution_ledger_persist_enabled:
        from nous.cognitive.ledger_store import LedgerStore

        ledger_store = LedgerStore(
            database,
            settings.agent_id,
            write_timeout_seconds=settings.execution_ledger_write_timeout_seconds,
            keyed_write_timeout_seconds=settings.execution_ledger_keyed_write_timeout_seconds,
            detail_enabled=settings.execution_ledger_detail_enabled,
        )
        runner.set_ledger_store(ledger_store)

        # Startup sweep: inline, awaited, bounded, guarded. Every row still
        # pending belongs to the previous process (one process per agent_id),
        # so its outcome is unknown. A row it races anyway is healed by the
        # owner's close, which accepts 'unknown'.
        try:
            n = await asyncio.wait_for(
                ledger_store.mark_orphans_unknown(older_than_seconds=None),
                timeout=30,
            )
            if n:
                logger.warning(
                    "Harness: %d execution-ledger rows orphaned by the previous process -> unknown",
                    n,
                )
        except Exception:
            logger.warning("Harness: startup execution-ledger sweep failed", exc_info=True)

        execution_ledger_task = asyncio.create_task(_execution_ledger_maintenance_loop(settings, ledger_store, runner))

    # Late-bind runner into SessionTimeoutMonitor so idle-timeout closures
    # take the canonical runner.end_conversation path (full cleanup + reflection)
    # rather than only cognitive.end_session. Mirrors the procedure_learner
    # late-binding above. Safe no-op if monitor is unavailable.
    if session_monitor is not None:
        session_monitor._runner = runner
        # Back-reference so runner.run_turn / stream_chat can synchronously
        # touch _last_activity at request-receipt time, closing the race
        # where a long in-flight turn would otherwise be closed mid-stream
        # by a monitor tick (the bus path is queued and turn_completed
        # only fires after the entire turn finishes).
        runner._session_monitor = session_monitor
    await _resume_owner_chat(heart, session_monitor)

    # F091: Retrieval Telemetry — what recall retrieved, and what it dropped.
    # Registered process-wide because the two retrieval paths are reached from
    # very different places (a tool closure and a cognitive-layer component).
    retrieval_log_retention_task = None
    retrieval_logger = None
    if settings.retrieval_telemetry_enabled:
        from nous.observability.retrieval_logger import set_active

        retrieval_logger = _build_retrieval_logger(settings, database)
        set_active(retrieval_logger)
        logger.info(
            "F091: RetrievalLogger wired (candidate_sample_rate=%.2f)",
            settings.retrieval_telemetry_candidate_sample_rate,
        )

        if getattr(settings, "retrieval_telemetry_retention_days", 0) > 0:
            retrieval_log_retention_task = asyncio.create_task(_retrieval_log_retention_loop(settings, database))

    # F035.4: Context Logger
    context_logger = None
    context_log_retention_task = None
    if settings.context_log_enabled:
        context_logger = _build_context_logger(settings, database)
        runner.set_context_logger(context_logger)
        logger.info("F035.4: ContextLogger wired (full_payload=%s)", settings.context_log_full_payload)

        # Audit OB-1: periodic retention sweep so nous_system.context_log and
        # behavior_snapshots don't grow unbounded (one row per API call). The
        # documented context_log_retention_days had zero consumers before this.
        # (context_log_retention_task initialized to None above the conditional.)
        if getattr(settings, "context_log_retention_days", 0) > 0:
            context_log_retention_task = asyncio.create_task(
                _context_log_retention_loop(settings, database), name="context-log-retention"
            )

    # F108 cutover: while NOUS_MODEL_CALL_LOG_ENABLED is on, the context endpoints read the model-call table (a call's
    # payload and section text from the text store, else from the ring by the row's id); off, they read the ring as
    # before, and nothing reads the new tables.
    context_view = None
    if settings.model_call_log_enabled:
        from nous.observability.context_view import TableContextView

        context_view = TableContextView(database, settings.agent_id, text_store, context_logger)
        logger.info("F108: the context endpoints read model_call_log; ContextLogger writes no context_log rows")
    elif context_logger is not None:
        from nous.observability.context_view import RingContextView

        context_view = RingContextView(context_logger)

    # F108: the agent work view's recording: one tool_call_log row per tool call and one agent_turn_log row per turn,
    # through the shared work_view_writer built with the model-call recorder above.
    tool_call_recorder = None
    if settings.tool_call_log_enabled:
        from nous.observability.tool_calls import ToolCallRecorder

        tool_call_recorder = ToolCallRecorder(work_view_writer, database, settings.agent_id, settings)
        runner.set_tool_call_recorder(tool_call_recorder)
        logger.info("F108: tool-call recorder wired (retention %d days)", settings.tool_call_retention_days)

    # One retention loop sweeps each work-view log that is on, by its own retention (0 days means no sweep), and the
    # model-call text whatever its flag says. With every log off it starts only while this agent still has text.
    # F111 PR B1: the promise gate's per-turn log, while the gate writes it.
    promise_gate_log_retention_task = None
    if promise_gate_on:
        promise_gate_log_retention_task = asyncio.create_task(
            _promise_gate_log_retention_loop(settings, database), name="promise-gate-log-retention"
        )
    work_view_retention_task = None
    if await _work_view_retention_needed(settings, database):
        work_view_retention_task = asyncio.create_task(
            _work_view_retention_loop(settings, database), name="work-view-retention"
        )
    elif settings.model_call_retention_days > 0:
        # No log was active at boot. Start its ordinary daily sweep on the first Models save.
        providers.start_retention = lambda: asyncio.create_task(
            _work_view_retention_loop(settings, database), name="work-view-retention"
        )

    # F099 Phase 2c: the continuation runner. None unless NOUS_CONTINUATION_ENABLED is on (and
    # CONTINUATION_RUNNER_READY, True since PR-2e), so the reconciler's pass below and the shutdown see none.
    continuation_runner = await _build_continuation_runner(
        settings, database=database, runner=runner, heart=heart, brain=brain, bus=bus, dispatcher=dispatcher
    )
    # F114: the goal hooks are bound here, before anything below can write a goal chain's report or run its turn.
    goal_driver = _build_goals(
        settings,
        database=database,
        heart=heart,
        continuation_runner=continuation_runner,
        runner=runner,
        dispatcher=dispatcher,
        api_client=api_client,
        bus=bus,
    )
    # F115 per-goal tools: the view is read before any loop or worker runs; a read that fails leaves it empty (no
    # tool is lifted) until the driver's start or its first tick reads it again.
    goal_tool_grants = goal_driver.tool_grants if goal_driver is not None else None
    if goal_tool_grants is not None:
        await goal_tool_grants.refresh()

    # F098: repair inbox writes the subtask worker lost (codex P1 on #694),
    # and (Phase C) write results to memory that no hook wrote.
    result_reconciler_task = None
    if settings.result_inbox_enabled or settings.result_memory_enabled:
        from nous.heart.result_reconciler import build_reconciler

        if settings.result_inbox_enabled:
            # The inbox reconciler's no-backfill watermark, recorded the first
            # time a process starts with the inbox flag on — before any worker
            # can finish a subtask. A failure here is retried by every
            # reconciler tick. Only the inbox flag records it: a process with
            # only the memory flag on must not start the inbox's clock.
            try:
                await heart.result_inbox.ensure_enabled_at()
            except Exception:
                logger.warning("F098: could not record when the result inbox was enabled", exc_info=True)
        result_reconciler = build_reconciler(
            database,
            heart.result_inbox,
            settings,
            heart.result_memory,
            continuation_wake=continuation_runner.wake if continuation_runner is not None else None,
        )
        result_reconciler_task = asyncio.create_task(
            _result_reconciler_loop(result_reconciler), name="result-reconciler"
        )

    # 011.1 + 012.2: Register subtask/schedule tools (after runner for inline execution)
    # F061 PR-3: pass bus so inline hardened subtasks emit subtask_outcome telemetry.
    if settings.subtask_enabled:
        from nous.api.tools import register_subtask_tools

        register_subtask_tools(dispatcher, heart, settings, runner=runner, bus=bus)

    # 012.3: Register programmatic tool calling (run_python)
    if settings.programmatic_tools_enabled:
        from nous.api.tools import register_programmatic_tools

        register_programmatic_tools(dispatcher, brain, heart, settings, cognitive=cognitive)

    # 011.1: Start SubtaskWorkerPool (needs runner + bus)
    subtask_pool = None
    if settings.subtask_enabled and bus is not None:
        try:
            from nous.handlers.subtask_worker import SubtaskWorkerPool

            subtask_pool = SubtaskWorkerPool(
                updates=owner_updates,
                runner=runner,
                heart=heart,
                settings=settings,
                bus=bus,
                http_client=handler_http,
            )
            if goal_driver is not None:
                # A team's runs: the ones a restart cut off are settled before any worker runs, and later those
                # past their time limit that no worker has.
                subtask_pool.before_start = goal_driver.lost_runs.at_start
                goal_driver.lost_runs.alive = subtask_pool.in_flight
            if not settings.tool_allowlist:
                await subtask_pool.start()
        except ImportError:
            logger.debug("SubtaskWorkerPool not available yet")

    # 011.1: Start TaskScheduler
    task_scheduler = None
    if settings.schedule_enabled:
        try:
            from nous.handlers.task_scheduler import TaskScheduler

            task_scheduler = TaskScheduler(heart, settings, bus=bus)
            if not settings.tool_allowlist:
                await task_scheduler.start()
        except ImportError:
            logger.debug("TaskScheduler not available yet")

    # F034: Heartbeat proactive monitoring
    dynamic_loader = None
    heartbeat_runner = None
    commitment_watcher = None  # F111: built with the heartbeat, given the DAG store below
    memory_write_health_check = None  # P4: bound to the companion's surface service below, when there is one
    if settings.heartbeat_enabled:
        try:
            from nous.heartbeat.checks import (
                DriveCheck,
                EmailCheck,
                HealthCheck,
                SelfInitiatedCheck,
            )
            from nous.heartbeat.finding_store import FindingStore
            from nous.heartbeat.registry import CheckRegistry
            from nous.heartbeat.runner import HeartbeatRunner
            from nous.heartbeat.schemas import EscalationConfig

            escalation_config = EscalationConfig(
                low_to_normal_hours=settings.heartbeat_escalation_low_to_normal_hours,
                normal_to_high_hours=settings.heartbeat_escalation_normal_to_high_hours,
                high_realert_hours=settings.heartbeat_escalation_high_realert_hours,
                accumulation_threshold=settings.heartbeat_escalation_accumulation_threshold,
            )
            from nous.heartbeat.known_fp import KnownFalsePositiveRules

            finding_store = FindingStore(
                escalation_config=escalation_config,
                known_fp_rules=KnownFalsePositiveRules(settings.heartbeat_known_fp_path or None),
            )

            registry = CheckRegistry()
            registry.register(HealthCheck(heart, brain, settings), permanent=True)
            registry.register(
                SelfInitiatedCheck(heart, brain, settings, embeddings=embedding_provider),
                permanent=True,
            )
            if autonomy is not None:
                _hook_check_intervals(autonomy, registry)

            # Audit HB-4: EmailCheck registration moved below, after the
            # heartbeat API client exists, so the F034.2 LLM classification tier
            # is actually wired (previously EmailCheck(settings) was built with
            # no llm_callable → the tier was dead and every email fell back to
            # 4-keyword matching).

            if settings.heartbeat_drive_enabled and settings.google_service_account_json:
                registry.register(DriveCheck(settings, heart=heart))

            # F035.3: Behavioral drift detection
            if settings.drift_detection_enabled and bus is not None:
                from nous.heartbeat.checks import BehaviorDriftCheck

                drift_check = BehaviorDriftCheck(
                    heart=heart,
                    brain=brain,
                    settings=settings,
                    bus_stats=bus.stats,
                    db=database,
                )
                registry.register(drift_check)
                logger.info("F035.3: BehaviorDriftCheck registered (interval=%ds)", drift_check.interval)

            # Precision plan P4: memory write health (dashboard-only findings)
            if settings.memory_write_health_enabled:
                from nous.heartbeat.memory_write_health_check import MemoryWriteHealthCheck

                memory_write_health_check = MemoryWriteHealthCheck(database, settings.agent_id)
                registry.register(memory_write_health_check)
                logger.info("P4: MemoryWriteHealthCheck registered")

            # F034.5: Create dynamic check loader
            from nous.heartbeat import check_guard
            from nous.heartbeat.dynamic import DynamicCheckLoader
            from nous.llm.jobs import override

            dynamic_loader = DynamicCheckLoader(
                db=database,
                registry=registry,
                agent_id=settings.agent_id,
                max_checks=settings.heartbeat_max_dynamic_checks,
                model_override=lambda: override(
                    settings, "background_check", settings.heartbeat_model or settings.background_model
                ),
                default_timeout=settings.heartbeat_default_check_timeout,
                guards=check_guard.context_for(settings, bus, database),  # F107 phase 3
            )

            # Create dedicated API client for heartbeat (isolated connection pool)
            heartbeat_api_client = create_client(settings, recorder=model_call_recorder)
            await heartbeat_api_client.start()
            logger.info("F034: Heartbeat API client created (isolated from main runner)")

            # Audit HB-4: register EmailCheck WITH an llm_callable so the F034.2
            # LLM classification tier is reachable (uses the isolated heartbeat
            # client + the configured background model). Falls back to keyword
            # classification automatically if the call returns empty/raises.
            if settings.heartbeat_email_enabled and settings.email_user:
                from nous.handlers import call_background_llm

                _email_model = settings.heartbeat_model or settings.background_model

                async def _email_llm_classify(prompt: str) -> str:
                    resp = await call_background_llm(
                        heartbeat_api_client,
                        _email_model,
                        "You are an email triage classifier.",
                        prompt,
                        max_tokens=1024,  # room to think first: at 16, Sonnet 5.6 left some answers empty
                        purpose="email_classify",
                    )
                    return resp or ""

            # F111 PR B1: the overdue watcher runs as a task of the heartbeat runner and pings through its Telegram
            # send (the closure reads heartbeat_runner, bound just below, before start()).
            if settings.promise_watcher_enabled:
                from nous.heartbeat.commitment_watcher import CommitmentWatcher
                from nous.heartbeat.send_result import SendResult

                async def _watcher_send(message: str, *, source_key: str | None = None) -> SendResult:
                    return await heartbeat_runner._send_telegram(message, source_key=source_key)

                commitment_watcher = CommitmentWatcher(
                    commitment_store, settings, _watcher_send, classifier=promise_classifier, with_updates=True
                )
                if autonomy is not None:
                    autonomy.on_apply("promise_watcher_interval_seconds", commitment_watcher.interval_changed)
                runner.set_commitment_watcher(commitment_watcher)  # the dead-man line on chat replies

            heartbeat_runner = HeartbeatRunner(
                updates=owner_updates,
                settings=settings,
                registry=registry,
                runner=runner,
                brain=brain,
                heart=heart,
                bus=bus,
                http_client=handler_http,
                finding_store=finding_store,
                api_client=heartbeat_api_client,
                dynamic_loader=dynamic_loader,
                commitment_watcher=commitment_watcher,
            )

            # Audit HB-4 (review P2): register EmailCheck AFTER the runner exists
            # so the LLM classification tier is gated by the same heartbeat daily
            # token budget as every other LLM call (budget_check). Without this
            # the email LLM ran unbudgeted — a first-deploy backlog of unseen
            # mail could burst Haiku calls with no accounting. The registry is
            # read live by the tick loop, so registering before start() is fine.
            if settings.heartbeat_email_enabled and settings.email_user:
                from nous.heartbeat.mail import MailReview

                registry.register(
                    EmailCheck(
                        settings,
                        llm_callable=_email_llm_classify,
                        review=MailReview(settings, heartbeat_runner),
                        budget_check=heartbeat_runner._has_budget,
                    )
                )
                logger.info("F034.2: EmailCheck registered with LLM tier (budget-gated)")

            # Fault detector checks (decision 28f021a0, migration 077).
            # Land-dark: only registered when fault_detector_enabled=True.
            if getattr(settings, "fault_detector_enabled", False):
                try:
                    from nous.heartbeat.fault_detector import (
                        ProcessFaultCheck,
                        RetrievalCanaryCheck,
                    )

                    # ProcessFaultCheck watches sleep phases only; with sleep
                    # disabled no SleepHandler/recorder exists, so stale rows
                    # from an earlier deployment would age into missed-run
                    # findings for a subsystem the operator turned off.
                    if settings.sleep_enabled:
                        registry.register(
                            ProcessFaultCheck(
                                db=database,
                                settings=settings,
                                agent_id=settings.agent_id,
                            )
                        )
                        logger.info("Fault detector: ProcessFaultCheck registered")
                    else:
                        logger.info("Fault detector: ProcessFaultCheck skipped (sleep disabled)")
                    canary_path = getattr(settings, "fault_detector_canary_path", "")
                    if canary_path:
                        registry.register(RetrievalCanaryCheck(heart=heart, settings=settings))
                        logger.info("Fault detector: RetrievalCanaryCheck registered (canary_path=%s)", canary_path)
                    else:
                        logger.info("Fault detector: RetrievalCanaryCheck skipped (fault_detector_canary_path not set)")
                except Exception:
                    logger.warning("Fault detector check registration failed", exc_info=True)

            await heartbeat_runner.start()
        except ImportError:
            logger.debug("Heartbeat not available yet")

    if settings.promise_watcher_enabled and heartbeat_runner is None:
        logger.warning("F111 promise watcher enabled but the heartbeat is off (NOUS_HEARTBEAT_ENABLED); not run")

    # F034.5: Register heartbeat check management tools
    if heartbeat_runner and heartbeat_runner.dynamic_loader:
        from nous.api.tools import register_heartbeat_tools

        register_heartbeat_tools(dispatcher, heartbeat_runner.dynamic_loader)

    # Harness Phase 3 §3.13: built BEFORE the DAG block so the orchestrator
    # can push approval cards. Only the constructor moves — it needs only the
    # database, settings and heart; the composer, ActionRouter,
    # register_a2ui_tools and the sweep task need the DAG store and
    # orchestrator, so they stay in the A2UI block below.
    surface_service = None
    push_service = None
    check_audit_task = None
    if settings.a2ui_enabled:
        from nous.a2ui.push import PushService
        from nous.a2ui.service import SurfaceService

        # F097 §6.1: built BEFORE the surface service, which is itself built
        # before the first expiry sweep — that startup sweep can send
        # dismisses, and a push service constructed after it would miss them.
        # Construction never touches the network and never raises on a bad
        # config: it records the reason and reports itself unconfigured.
        push_service = PushService(database, settings)
        owner_updates.push = push_service
        surface_service = SurfaceService(database, settings, heart=heart, push=push_service)
        dispatcher.action_step = surface_service.action_step
        if memory_write_health_check is not None:
            # P4: the companion card with an Acknowledge button per tripped rule (priority 0, never a ping).
            memory_write_health_check.set_surface_service(surface_service)
        tool_notes_review = getattr(sleep_handler, "_tool_notes", None)
        if tool_notes_review is not None:
            # F108 Phase 3: the quiet owner card for guard-caused tool patterns (never a note, never a ping).
            tool_notes_review.set_surface_service(surface_service)
        if continuation_runner is not None:
            # F099 Phase 3a: the owner's cards. The runner (and its publisher) were built earlier and need the service
            # only for the card leg; a deployment without the companion never binds one, and every card step is a no-op.
            continuation_runner.set_surface_service(surface_service)
        if settings.check_audit_enabled:
            # Scorer v5: the owner's weekly spot check of completion checks. Its own loop, started here because it
            # needs the service; cancelled in shutdown_components.
            from nous.audits.check_audit import CheckAuditSampler

            check_audit_task = asyncio.create_task(
                CheckAuditSampler(database, settings.agent_id, surface_service, settings).run()
            )
            logger.info("Check audits: the weekly sampler is on")

    # F038: DAG Orchestration
    dag_orchestrator = None
    dag_store = None
    if settings.dag_enabled:
        try:
            from nous.dag.delivery import DAGResultDelivery
            from nous.dag.orchestrator import DAGOrchestrator
            from nous.dag.store import DAGStore

            dag_store = DAGStore(database, agent_id=settings.agent_id, settings=settings)
            # F087: carries a finished DAG's outcome to the bus, an optional
            # agent-authored summary, and Telegram. Without it a DAG that
            # completes after hours of work is never announced at all.
            dag_delivery = DAGResultDelivery(
                settings,
                updates=owner_updates,
                agent_id=settings.agent_id,
                bus=bus,
                runner=runner,
                # F098: durability backstop for the inbox listener below.
                inbox=heart.result_inbox if settings.result_inbox_enabled else None,
                # F099: a continue DAG's push stands down; a lineage DAG gets no summary turn
                intentions=heart.intentions,
            )
            if bus is not None and settings.result_inbox_enabled:
                from nous.heart.result_inbox import ResultInboxDagListener

                # F098: the first consumer of dag.completed / dag.failed.
                ResultInboxDagListener(heart.result_inbox, settings).register(bus)
                logger.info("F098: result inbox listening for DAG terminal events")
            dag_orchestrator = DAGOrchestrator(
                store=dag_store,
                subtask_mgr=heart.subtasks,
                dynamic_loader=dynamic_loader,
                bus=bus,
                settings=settings,
                delivery=dag_delivery,
                # Audit DG-5: pass the LLM client so F066.1 free-form fix
                # dispatch actually runs when dag_fix_llm_dispatch_enabled=true
                # (prod). Previously llm_client defaulted to None → the flag was
                # inert and every fix node used rule-based dispatch only.
                llm_client=api_client,
                # Harness Phase 3: pushes and closes approval cards.
                surface_service=surface_service,
                # F123: a workflow node's persona, looked up at each launch.
                persona_resolver=partial(worker_options.resolve_persona, heart, settings),
            )

            if continuation_runner is not None:
                # F099 2e: an owner's cancel stops the DAGs of its lineage through the orchestrator.
                continuation_runner.set_cancel_dag(dag_orchestrator.cancel_dag)

            if heartbeat_runner is not None:
                heartbeat_runner.dag_orchestrator = dag_orchestrator
                # F087: the heartbeat loop is the orchestrator's only clock.
                # dag_create checks this flag and refuses when it is False.
                dag_orchestrator.clock_wired = True
                logger.info("F038: DAG orchestrator wired to heartbeat runner")
                if commitment_watcher is not None:
                    # F111: an overdue promise's wake-up is a DAG (the owner's switch decides whether one is made).
                    commitment_watcher.set_dag(dag_store, dag_orchestrator)
            else:
                # F087: previously silent. Tools registered regardless of the
                # tick being wired, so with the heartbeat disabled the agent
                # could create DAGs that launch wave-0 and then never advance
                # — no error anywhere. Fail loud instead.
                logger.error(
                    "F038/F087: DAG orchestration is enabled but no heartbeat "
                    "runner exists, so nothing will ever advance a DAG. "
                    "dag_create will refuse until NOUS_HEARTBEAT_ENABLED=true "
                    "(or set NOUS_DAG_ENABLED=false to hide the tools)."
                )

            from nous.api.tools import register_dag_tools

            register_dag_tools(dispatcher, dag_store, dag_orchestrator, settings=settings, runner=runner)

            # F064.1: late-bind DAGStore so runner._tool_loop can fire
            # activity pings to dag_nodes.last_activity_at for subtasks
            # running under a DAG node.
            runner.set_dag_store(dag_store)

            logger.info("F038: DAG orchestration enabled")

            # F064.6: work-queue ingress check. Lives inside the DAG-init
            # block because the check needs dag_store + dag_orchestrator
            # to dispatch DAGs for work items. Master flag default off.
            if settings.work_queue_enabled and heartbeat_runner is not None:
                try:
                    from nous.heart.work_queue import WorkQueueItemManager
                    from nous.heartbeat.work_queue import (
                        WorkQueueCheck,
                        build_adapter,
                    )

                    wq_items_mgr = WorkQueueItemManager(
                        database,
                        settings.agent_id,
                    )
                    wq_check = WorkQueueCheck(
                        adapter=build_adapter(settings),
                        items_mgr=wq_items_mgr,
                        dag_store=dag_store,
                        orchestrator=dag_orchestrator,
                        settings=settings,
                    )
                    heartbeat_runner.registry.register(wq_check)
                    logger.info(
                        "F064.6: WorkQueueCheck registered (source=%s, interval=%ds)",
                        settings.work_queue_source,
                        settings.work_queue_interval_seconds,
                    )
                except Exception:
                    logger.warning(
                        "F064.6: WorkQueueCheck registration failed",
                        exc_info=True,
                    )
        except ImportError:
            logger.debug("F038: DAG module not available yet")

    # Harness Phase 2.8: compensation lives at the dispatch layer, so it is
    # wired independently of any consumer. set_snapshot_store reaches every
    # runner fork too, including the heartbeat runner's (forked in
    # HeartbeatRunner.start, before this line). The A2UI block below only
    # consumes it (review.revert, the Revert button, the auto review card).
    _comp_registry = None
    _snap_store = None
    if settings.compensation_enabled:
        from nous.api.compensation import CompensationRegistry, SnapshotStore, register_compensators

        _comp_registry = CompensationRegistry()
        register_compensators(_comp_registry)
        _snap_store = SnapshotStore(database, settings.agent_id)
        runner.set_snapshot_store(_snap_store, settings.workspace_dir)
        logger.info("Harness: compensation registry wired (%d compensators)", len(_comp_registry._compensators))

    # F092: A2UI companion surfaces (the SurfaceService itself is built above
    # the DAG block — Harness Phase 3).
    action_router = None
    a2ui_sweep_task = None
    if settings.a2ui_enabled:
        from nous.a2ui.actions import ActionRouter
        from nous.a2ui.compose import SurfaceComposer
        from nous.a2ui.sources import build_default_registry
        from nous.a2ui.tools import register_a2ui_tools

        # F092.1: ephemeral micro-apps. The composer needs the same client
        # the background handlers use; the source registry gives every
        # micro-app its server-resolved data (self-sourcing, extended from
        # the Phase 2 template guard).
        composer = None
        if settings.a2ui_compose_enabled:
            # The agent-authored dashboard source reuses the run_python
            # sandbox verbatim (one set of guards, two return shapes), so it
            # is registered only when programmatic tools are actually enabled.
            _run_script = None
            if settings.a2ui_agent_script_source_enabled and settings.programmatic_tools_enabled:
                from nous.api.tools import create_programmatic_tools

                _run_script = create_programmatic_tools(brain, heart, settings)["run_script_structured"]
            composer = SurfaceComposer(
                api_client,
                settings,
                build_default_registry(
                    heart=heart,
                    brain=brain,
                    dag_store=dag_store,
                    heartbeat_runner=heartbeat_runner,
                    database=database,
                    health_db_path=settings.a2ui_health_db_path or None,
                    run_script=_run_script,
                    # Lets the registry DERIVE its resolution budget from the
                    # enclosing tool/compose timeouts instead of assuming the
                    # defaults.
                    settings=settings,
                ),
            )
        action_router = ActionRouter(
            database,
            settings,
            surface_service,
            heart=heart,
            brain=brain,
            heartbeat_runner=heartbeat_runner,
            dag_orchestrator=dag_orchestrator,
            composer=composer,
            compensation_registry=_comp_registry,
            snapshot_store=_snap_store,
            continuation_runner=continuation_runner,
        )
        register_a2ui_tools(
            dispatcher,
            surface_service,
            brain=brain,
            dag_store=dag_store,
            composer=composer,
            heartbeat_runner=heartbeat_runner,
            snapshot_store=_snap_store,
            compensation_registry=_comp_registry,
        )
        from nous.a2ui.page_publish import register_page_tool

        surface_service.page_sources = composer._sources if composer else build_default_registry(
            heart=heart, brain=brain, dag_store=dag_store, heartbeat_runner=heartbeat_runner,
            database=database, settings=settings,
        )
        register_page_tool(dispatcher, surface_service, autonomy)
        if settings.compensation_auto_review_enabled and _snap_store is not None:
            from nous.a2ui.tools import make_action_review_pusher

            runner.set_action_review_pusher(make_action_review_pusher(surface_service, _snap_store, _comp_registry))
            # codex P1 on #652: startup sweep for pending cards left by a crash
            try:
                n = await asyncio.wait_for(runner.sweep_pending_cards(), timeout=30)
                if n:
                    logger.info("Harness: startup sweep retried %d pending compensation card(s)", n)
            except Exception:
                logger.warning("Harness: startup pending-card sweep failed", exc_info=True)

        if autonomy is not None:

            def question_setting_changed(current, old, new):
                if old == "on" and new != "on":
                    surface_service._schedule_bg(_sweep_night_questions(surface_service, disable=True))

            def news_setting_changed(current, old, new):
                if old != "off" and new == "off" and current.night_question_mode == "on":
                    surface_service._schedule_bg(_sweep_night_questions(surface_service, disable=True))

            autonomy.on_apply("night_question_mode", question_setting_changed)
            autonomy.on_apply("later_news_mode", news_setting_changed)
        a2ui_sweep_task = asyncio.create_task(_a2ui_sweep_loop(settings, surface_service))
        logger.info("F092: A2UI companion enabled (push_surface + /a2ui routes + sweep)")

    # F112: the MCP client, after the last register_* call. start() registers the allowed tools of the enabled
    # servers (within the host's optional pin) from the stored rows and connects to no server; the /integrations/mcp
    # routes reload it after every change. Off: nothing of nous.mcp_client is imported. A failed start keeps what it
    # registered before the failure (it logs which); Nous starts all the same.
    mcp_client = None
    if settings.mcp_client_enabled:
        from nous.mcp_client import McpClientManager
        from nous.mcp_client.registry import McpRegistry

        mcp_client = McpClientManager(dispatcher, McpRegistry(database, settings.agent_id), settings, bus)
        if autonomy is not None:  # the owner's tool cap, set on the dashboard, re-plans the tools at once
            autonomy.on_apply("mcp_client_tools_per_server", mcp_client.cap_changed)
            autonomy.on_apply("mcp_client_schema_max_chars", mcp_client.cap_changed)
        try:
            await mcp_client.start()
            from nous.mcp_client.gmail_check import GmailCheck

            mcp_client.gmail = GmailCheck(settings, heart, mcp_client, owner_updates, api_client, heartbeat_runner)
            mcp_client.gmail.start()
        except Exception as exc:
            logger.warning(
                "F112: MCP client start failed (%s); %d MCP tool(s) registered before it",
                type(exc).__name__,
                len(mcp_client.registered()),
            )

    if settings.tool_allowlist:
        dispatcher.validate_allowlist()
        # Do not pick up a pending schedule before validating the complete registry.
        if subtask_pool is not None:
            await subtask_pool.start()
        if task_scheduler is not None:
            await task_scheduler.start()

    # F099 Phase 2c: started last, once every tool and component a continuation turn may use exists.
    if continuation_runner is not None:
        await continuation_runner.start()
    # F114: the goal driver's loop, once the runner that works its sessions runs.
    if goal_driver is not None:
        await goal_driver.start()
    # With goals that may run any command, the view reads itself again each tick, whatever a driver tick takes.
    if goal_tool_grants is not None and goal_tool_grants.commands_on:
        goal_tool_grants.start_loop()
    # F115: a locked tool name that matches no tool registered by now locks nothing (an MCP tool may connect later).
    if autonomy is not None:
        autonomy.warn_unknown_locks(dispatcher.is_registered)
        autonomy.sandbox.start()  # F125: the sandbox's settings files, now, at each change and once a minute

    return {
        "database": database,
        "brain": brain,
        "heart": heart,
        "cognitive": cognitive,
        "runner": runner,
        "dispatcher": dispatcher,
        "embedding_provider": embedding_provider,
        "search_rebuild": search,
        "web_http": web_http,
        "bus": bus,
        "session_monitor": session_monitor,
        "handler_http": handler_http,
        "identity_manager": identity_manager,
        "subtask_pool": subtask_pool,
        "task_scheduler": task_scheduler,
        "decision_reviewer": decision_reviewer,
        "strategy_card_distiller": strategy_card_distiller,
        "api_client": api_client,
        "sleep_handler": sleep_handler,
        "rubric_manager": rubric_manager,
        "rubric_evolver": rubric_evolver if bus else None,
        "heartbeat_runner": heartbeat_runner,
        "dag_orchestrator": dag_orchestrator,
        "continuation_runner": continuation_runner,
        "goal_driver": goal_driver,
        "goal_tool_grants": goal_tool_grants,
        "context_logger": context_logger,
        "context_view": context_view,
        "context_log_retention_task": context_log_retention_task,
        "work_view_writer": work_view_writer,
        "action_check_writer": dispatcher.action_watch.writer,
        "action_check_retention_task": asyncio.create_task(dispatcher.action_watch.retain()),
        "tool_call_recorder": tool_call_recorder,
        "model_call_recorder": model_call_recorder,
        "model_call_text_store": text_store,
        "work_view_retention_task": work_view_retention_task,
        "promise_gate_log_retention_task": promise_gate_log_retention_task,
        "result_reconciler_task": result_reconciler_task,
        "retrieval_log_retention_task": retrieval_log_retention_task,
        "retrieval_logger": retrieval_logger,
        "ledger_store": ledger_store,
        "execution_ledger_task": execution_ledger_task,
        "surface_service": surface_service,
        "push_service": push_service,
        "owner_updates": owner_updates,
        "action_router": action_router,
        "a2ui_sweep_task": a2ui_sweep_task,
        "check_audit_task": check_audit_task,
        "mcp_client": mcp_client,
        "sandbox_services": sandbox_services,
        "service_store": service_store,
        "autonomy": autonomy,
        "providers": providers,
        "outside_judge": outside_judge,
        "judge_second": judge_second,
    }


async def shutdown_components(components: dict) -> None:
    """Graceful shutdown in reverse order."""
    logger.info("Shutting down Nous...")

    if search := components.get("search_rebuild"):
        await search.close()

    # F114: no goal session may start while the continuation runner winds down.
    goal_driver = components.get("goal_driver")
    if goal_driver is not None:
        await goal_driver.stop()

    # F115: the autonomy store stops reading its saved settings again, if it still was.
    autonomy = components.get("autonomy")
    if autonomy is not None:
        await autonomy.close()

    # F099: stop the continuation runner first: its turns spawn work and write rows. Each running arrival
    # releases its claim without an attempt.
    continuation_runner = components.get("continuation_runner")
    if continuation_runner is not None:
        await continuation_runner.stop()
        if components.get("goal_driver") is not None:  # F114: no goal hook outlives the driver
            continuation_runner.set_goals(None)
            continuation_runner.set_goal_turns(None)
            continuation_runner.set_team_start(None)
            if components.get("runner") is not None:
                components["runner"].set_team_outward_check(None)
                components["runner"].set_team_delivery_check(None)
    if components.get("goal_tool_grants") is not None and components.get("runner") is not None:
        components["runner"].set_goal_lift(None)  # F115: nor does the per-goal tool grant hook
        if getattr(components["goal_tool_grants"], "commands_on", False) is True:
            # Nor the commands hook, nor the view's own loop.
            components["runner"].set_goal_commands(None)
            await components["goal_tool_grants"].stop_loop()

    # F034: Stop heartbeat before other components
    heartbeat_runner = components.get("heartbeat_runner")
    if heartbeat_runner:
        await heartbeat_runner.stop()

    # F087: the delivery sweep is detached from tick() so it cannot stall the
    # heartbeat loop, which means it can still be in flight here — holding a
    # DB session and a half-finished notification. Drain it after the
    # heartbeat has stopped launching new ones but BEFORE the pool closes,
    # bounded so a hung Telegram call cannot block shutdown.
    dag_orchestrator = components.get("dag_orchestrator")
    if dag_orchestrator is not None:
        try:
            await asyncio.wait_for(dag_orchestrator.wait_for_delivery(), timeout=30)
        except TimeoutError:
            logger.warning(
                "F087: in-flight DAG delivery did not finish within 30s — "
                "abandoning it; the sweep will re-deliver after restart"
            )
        except Exception:
            logger.warning("F087: error draining DAG delivery", exc_info=True)

    # F092: stop the surface expiry sweep
    a2ui_sweep = components.get("a2ui_sweep_task")
    if a2ui_sweep:
        a2ui_sweep.cancel()
        try:
            await a2ui_sweep
        except (asyncio.CancelledError, Exception):
            pass

    # Scorer v5: stop the weekly check-audit sampler
    check_audit_task = components.get("check_audit_task")
    if check_audit_task:
        check_audit_task.cancel()
        try:
            await check_audit_task
        except (asyncio.CancelledError, Exception):
            pass

    # F098: stop the result reconciler
    result_reconciler = components.get("result_reconciler_task")
    if result_reconciler:
        result_reconciler.cancel()
        try:
            await result_reconciler
        except (asyncio.CancelledError, Exception):
            pass

    # OB-1: stop the context-log retention sweep
    retention_task = components.get("context_log_retention_task")
    if retention_task:
        retention_task.cancel()
        try:
            await retention_task
        except (asyncio.CancelledError, Exception):
            pass

    # F108: stop the work-view retention sweep (and F111's promise_gate_log sweep)
    if (providers := components.get("providers")) is not None and providers.retention_task is not None:
        components["work_view_retention_task"] = providers.retention_task
    for name in ("work_view_retention_task", "promise_gate_log_retention_task", "action_check_retention_task"):
        sweep_task = components.get(name)
        if sweep_task:
            sweep_task.cancel()
            try:
                await sweep_task
            except (asyncio.CancelledError, Exception):
                pass

    # Harness Phase 1b: stop the ledger maintenance loop, then give in-flight
    # shielded ledger closes a bounded chance to land before the pool closes
    # (anything still pending is swept to 'unknown' at the next startup).
    execution_ledger_task = components.get("execution_ledger_task")
    if execution_ledger_task:
        execution_ledger_task.cancel()
        try:
            await execution_ledger_task
        except (asyncio.CancelledError, Exception):
            pass
    _runner = components.get("runner")
    # Turns that a stop cut off: a turn is waited for until its post_turn task exists, and then that task, so the
    # list is read again after each wait.
    try:
        async with asyncio.timeout(5):
            while _ledger_tasks := [
                t
                for t in (*getattr(_runner, "_ledger_pending_tasks", ()), *getattr(_runner, "_turns_pending", ()))
                if not t.done()
            ]:
                await asyncio.wait(_ledger_tasks)
    except TimeoutError:
        pass

    # F091: stop the retrieval-log retention sweep and unregister the sink so a
    # restarted process never writes through a logger bound to a closed pool.
    retrieval_retention_task = components.get("retrieval_log_retention_task")
    if retrieval_retention_task:
        retrieval_retention_task.cancel()
        try:
            await retrieval_retention_task
        except (asyncio.CancelledError, Exception):
            pass
    # Drain in-flight writes BEFORE unregistering and before the pool closes —
    # a fire-and-forget write caught by loop teardown is lost silently, since
    # the writer swallows its own errors.
    retrieval_logger = components.get("retrieval_logger")
    if retrieval_logger is not None:
        try:
            await retrieval_logger.drain()
        except Exception:
            logger.debug("F091: retrieval drain failed", exc_info=True)
    try:
        from nous.observability.retrieval_logger import set_active

        set_active(None)
    except Exception:
        pass

    # 011.1: Stop subtask pool and task scheduler first
    subtask_pool = components.get("subtask_pool")
    if subtask_pool:
        await subtask_pool.stop()
    task_scheduler = components.get("task_scheduler")
    if task_scheduler:
        await task_scheduler.stop()

    # 009.5: Stop decision reviewer
    decision_reviewer = components.get("decision_reviewer")
    if decision_reviewer:
        await decision_reviewer.stop()

    # 006: Stop session monitor and event bus first
    session_monitor = components.get("session_monitor")
    if session_monitor:
        await session_monitor.stop()

    bus = components.get("bus")
    if bus:
        await bus.stop()

    # Drain in-flight strategy-card distillation tasks before closing clients/DB.
    strategy_card_distiller = components.get("strategy_card_distiller")
    if strategy_card_distiller is not None:
        try:
            await strategy_card_distiller.shutdown()
        except Exception:
            logger.warning("StrategyCardDistiller shutdown error", exc_info=True)

    handler_http = components.get("handler_http")
    if handler_http:
        await handler_http.aclose()

    web_http = components.get("web_http")
    if web_http:
        await web_http.aclose()

    runner = components.get("runner")
    if runner:
        await runner.close()

    # F118 PR 3: the second judge's settings take no more changes and finish the one in flight, before the judges
    # close.
    judge_second = components.get("judge_second")
    if judge_second is not None:
        try:
            await judge_second.close()
        except Exception as exc:
            logger.warning("F118: the second judge's settings did not close cleanly (%s)", type(exc).__name__)

    # F118: no turn submits any more: the outside judge takes no more work, waits briefly for a verdict in flight and
    # cancels the rest, before the model client and the database close.
    outside_judge = components.get("outside_judge")
    if outside_judge is not None:
        from nous import judge as judge_slot

        judge_slot.set_current(None)
        try:
            await outside_judge.close()
        except Exception as exc:
            logger.warning("F118: the outside judge did not close cleanly (%s)", type(exc).__name__)

    # F112: no turn runs any more: close the MCP client's connections (bounded) and unregister its tools.
    sandbox_services = components.get("sandbox_services")
    if sandbox_services is not None:
        sandbox_services.close()
    mcp_client = components.get("mcp_client")
    if mcp_client is not None:
        try:
            await mcp_client.close()
        except Exception as exc:
            logger.warning("F112: MCP client close failed (%s)", type(exc).__name__)

    # Heart drains its replacement checks while both their model client and database are available.
    heart = components.get("heart")
    if heart:
        await heart.close()

    api_client = components.get("api_client")
    if api_client:
        await api_client.close()

    brain = components.get("brain")
    if brain:
        await brain.close()

    # F108: no model-call recorder outlives its writer. The browser loop's and the reranker's hooks are module-level
    # (per process), so they are cleared here, and so are the main client's and the embedder's. The heartbeat's client
    # was closed and dropped with the heartbeat.
    if components.get("model_call_recorder") is not None:
        from nous.browser import loop as browser_loop
        from nous.heart import reranker

        browser_loop.set_recorder(None)
        reranker.set_recorder(None)
        for hooked in (components.get("api_client"), components.get("embedding_provider")):
            if hooked is not None:
                hooked.set_recorder(None)

    # F108: the work-view rows still pending land before the pool closes. Every producer of turns has stopped by
    # here. drain() never raises; a write still running at the deadline keeps its own 30 s timeout and is logged.
    work_view_writer = components.get("work_view_writer")
    if work_view_writer is not None:
        await work_view_writer.drain(_WORK_VIEW_DRAIN_SECONDS)
    if components.get("action_check_writer") is not None:
        await components["action_check_writer"].drain(_WORK_VIEW_DRAIN_SECONDS)

    # F114: the goals' report hook is module-level (per process): no writer of a report runs any more.
    continuation.set_goal_report_channel(None)
    continuation.set_chain_limits(None)
    team_task.set_task_loader(None)
    team_task.set_outputs_loader(None)
    team_task.set_review_hooks(None)
    team_task.set_relay_credentials(None)
    team_task.set_box_start(None)
    register_shared_settings(None)  # nothing reads it any more; a later probe in this process reads the env again
    from nous.runtime_config import RuntimeConfig

    RuntimeConfig.get().store = None  # as the shared Settings: a later start in this process decides again

    # F097: the phone alerts and dismissals still being sent.
    companion_cards = components.get("surface_service")
    if companion_cards is not None:
        try:
            await companion_cards.drain()
        except Exception:
            logger.warning("F097: error draining the companion's alerts", exc_info=True)

    if updates := components.get("owner_updates"):
        await updates.close()

    database = components.get("database")
    if database:
        await database.disconnect()  # F1: disconnect() not close()

    logger.info("Nous shutdown complete.")


def build_app(settings: Settings) -> Starlette:
    """Build the combined Starlette app with REST + MCP.

    Uses Starlette lifespan for component lifecycle management (F2/F3).
    """
    # Closure to share components between lifespan and app
    components: dict = {}

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        # Startup
        nonlocal components
        components.update(await create_components(settings))
        if updates := components.get("owner_updates"):
            updates.chat = app.state.owner_chat
        background_files = BackgroundFiles(app.state.owner_chat)
        if dispatcher := components.get("dispatcher"):
            dispatcher.background_files = background_files.keep
        background_files.start()
        peers = app.state.owner_chat.peers
        peer_worker = peer_turns = None
        if peers and peers.enabled():
            from nous.peers import receive
            from nous.peers.turns import Turns

            peers.turns = Turns(peers, components["api_client"], components["dispatcher"],
                                components["owner_updates"], components.get("surface_service"))
            if router := components.get("action_router"):
                router.peer_turns = peers.turns
            await peers.turns.refresh()
            peer_worker = asyncio.create_task(peers.run(), name="peer-delivery")
            peer_turns = asyncio.create_task(receive.run(peers.turns), name="peer-turns")

        # Store on app.state for access in tests
        app.state.components = components

        logger.info("Nous started: %s (%s)", settings.agent_name, settings.agent_id)
        logger.info(
            "API: max_turns=%d, workspace=%s",
            settings.max_turns,
            settings.workspace_dir,
        )
        # Armed only once startup is done: a slow startup is not a stall.
        watchdog = start_event_loop_watchdog(settings)
        app.state.entry_notice_task = _start_entry_notice(app, settings)
        # The migrations ran in create_components; the first sweep runs in this task, not before the app serves.
        app.state.chat_retention_task = asyncio.create_task(
            _owner_chat_retention_loop(app.state.owner_chat), name="owner-chat-retention"
        )
        try:
            yield
        finally:
            # Also on an exception thrown in at `yield`: the timer is
            # process-global and must not outlive the app it guards.
            await _stop_task(peer_turns)
            await _stop_task(peer_worker)
            await stop_event_loop_watchdog(watchdog)
            await _stop_task(app.state.entry_notice_task)
            await _stop_task(app.state.chat_retention_task)  # before the database closes
            await _entry_notice_at_shutdown(app, settings)

        # Shutdown (reverse order)
        await app.state.owner_chat.close()  # F127: its turns use every component below
        await background_files.close()
        # MCP session manager cleanup (F25)
        mcp_manager = getattr(app.state, "mcp_manager", None)
        if mcp_manager:
            try:
                await mcp_manager.close()
            except Exception:
                logger.warning("MCP session manager cleanup failed")

        await shutdown_components(components)

    # Import here to avoid circular imports at module level
    from nous.api.background_files import BackgroundFiles
    from nous.api.rest import create_app

    app = create_app(
        runner=_lazy_component(components, "runner"),
        brain=_lazy_component(components, "brain"),
        heart=_lazy_component(components, "heart"),
        cognitive=_lazy_component(components, "cognitive"),
        database=_lazy_component(components, "database"),
        settings=settings,
        lifespan=lifespan,
        identity_manager=_lazy_component(components, "identity_manager"),
        bus=_lazy_component(components, "bus"),
        sleep_handler=_lazy_component(components, "sleep_handler"),
        rubric_manager=_lazy_component(components, "rubric_manager"),
        rubric_evolver=_lazy_component(components, "rubric_evolver"),
        heartbeat_runner=_lazy_component(components, "heartbeat_runner"),
        session_monitor=_lazy_component(components, "session_monitor"),
        context_logger=_lazy_component(components, "context_logger"),
        surface_service=_lazy_component(components, "surface_service"),
        push_service=_lazy_component(components, "push_service"),
        action_router=_lazy_component(components, "action_router"),
        dag_orchestrator=_lazy_component(components, "dag_orchestrator"),
        continuation_runner=_lazy_component(components, "continuation_runner"),
        goal_driver=_lazy_component(components, "goal_driver"),
        goal_tool_grants=_lazy_component(components, "goal_tool_grants"),
        tool_call_recorder=_lazy_component(components, "tool_call_recorder"),
        model_call_recorder=_lazy_component(components, "model_call_recorder"),
        model_call_text_store=_lazy_component(components, "model_call_text_store"),
        context_view=_lazy_component(components, "context_view"),
        mcp_client=_lazy_component(components, "mcp_client"),
        service_store=_lazy_component(components, "service_store"),
        sandbox_services=_lazy_component(components, "sandbox_services"),
        autonomy=_lazy_component(components, "autonomy"),
        dispatcher=_lazy_component(components, "dispatcher"),
        judge_second=_lazy_component(components, "judge_second"),
    )

    if settings.mcp_enabled:
        try:
            from nous.api.mcp import create_mcp_server

            # MCP server needs real components, which are only available after lifespan starts.
            # We mount a lazy ASGI app that creates the MCP server on first request.
            _mcp_manager = None

            async def mcp_asgi(scope, receive, send):
                nonlocal _mcp_manager
                if _mcp_manager is None:
                    _mcp_manager = create_mcp_server(
                        runner=components["runner"],
                        brain=components["brain"],
                        heart=components["heart"],
                        settings=settings,
                        guest_session=app.state.owner_chat.guest_session,
                    )
                    app.state.mcp_manager = _mcp_manager
                await _mcp_manager.handle_request(scope, receive, send)

            # The MCP server requires the owner's secret or the MCP key, under the same switch as chat.
            app.routes.append(Mount("/mcp", app=app.state.entry_gate.asgi(mcp_asgi, name="/mcp")))
            logger.info("MCP server mounted at /mcp")
        except ImportError:
            logger.warning("MCP dependencies not installed, skipping MCP server")

    return app


class _LazyProxy:
    """Proxy that defers attribute access to a dict-backed component.

    Allows create_app() to receive component references before lifespan
    has initialized them. All attribute access is forwarded to the actual
    component once it's available.
    """

    def __init__(self, components: dict, key: str) -> None:
        object.__setattr__(self, "_components", components)
        object.__setattr__(self, "_key", key)

    def _resolve(self):
        components = object.__getattribute__(self, "_components")
        key = object.__getattribute__(self, "_key")
        obj = components.get(key)
        if obj is None:
            raise RuntimeError(f"Component '{key}' not yet initialized — lifespan hasn't started")
        return obj

    def __getattr__(self, name):
        return getattr(self._resolve(), name)

    def __bool__(self):
        # Truthiness reflects whether the component is initialized. Without
        # this, Python falls back to __len__, which raises on components that
        # are not sized (e.g. SessionTimeoutMonitor) — breaking `if proxy`
        # guards such as the one in /events/stats.
        components = object.__getattribute__(self, "_components")
        key = object.__getattribute__(self, "_key")
        return components.get(key) is not None

    def __len__(self):
        return len(self._resolve())


def _lazy_component(components: dict, key: str) -> _LazyProxy:
    """Create a lazy proxy for a component that will be initialized in lifespan."""
    return _LazyProxy(components, key)


def main() -> None:
    """Entry point — parse settings, build app, run server."""
    settings = Settings()

    # Configure logging
    configure_logging(getattr(logging, settings.log_level.upper(), logging.INFO))

    logger.info("Starting Nous agent: %s (%s)", settings.agent_name, settings.agent_id)
    logger.info("Model: %s", settings.model)
    logger.info("Database: %s:%s/%s", settings.db_host, settings.db_port, settings.db_name)
    logger.info("MCP: %s", "enabled" if settings.mcp_enabled else "disabled")

    if not settings.brave_search_api_key:
        logger.warning("BRAVE_SEARCH_API_KEY not set — web_search will be unavailable")

    from nous.api.browser_setup import application

    app = application(settings, build_app)

    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )


if __name__ == "__main__":
    main()
