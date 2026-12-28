"""F061: shared hardened-execution helper.

Used by BOTH the background subtask worker (``subtask_worker.py``) and the
inline ``await_result=True`` path in ``api/tools.py::spawn_task``. A single
executor closes the dominant silent-failure vector that the spec review
flagged: an inline path with no validator+retry would relocate the bug F061
exists to fix.

Contract:

- Caller is responsible for cleanup (``end_conversation``).
- Persistence is done HERE (via ``heart.subtasks.complete()`` or ``.fail()``)
  with the full ``final_outcome``, ``report_jsonb``, ``attempts``, and token
  counters populated. Worker/inline don't need to repeat that bookkeeping.
- On exception inside ``run_turn``, the per-attempt ``try/except`` ensures
  ``last_result`` is always non-None when ``_persist_outcome`` runs (the
  silent-failure reviewer's P1.3 finding).
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import jsonschema
import referencing
import referencing.exceptions

from nous import judge as outside_judge  # F118: the running judge's accessor only (nous/judge/__init__.py)
from nous import team_handoff, team_task, worker_options
from nous.api.execution_context import ExecutionContext
from nous.api.subtask_tools import (
    SubtaskReportCollector,
    build_submit_final_report_schema,
    build_typed_report_schema,
    make_submit_final_report_executor,
)
from nous.api.tools import build_subtask_prefix
from nous.cognitive import finish_checks
from nous.cognitive.claim_verifier import ClaimVerifier, runner_path
from nous.heart.job_runs import FIX_KEY, FIX_SCHEMA_KEY
from nous.heart.subtask_report import SubtaskReport
from nous.heart.subtask_validator import ValidationResult, validate_report
from nous.resource_link_privacy import links_in, resource_link_scope

logger = logging.getLogger(__name__)


def _retrieve_nothing(uri: str) -> Any:
    """A reference to a schema outside the payload schema is not retrieved: it cannot be resolved."""
    raise referencing.exceptions.NoSuchResource(ref=uri)


_PAYLOAD_SCHEMA_REGISTRY = referencing.Registry(retrieve=_retrieve_nothing)  # type: ignore[call-arg]


def validate_payload(instance: Any, schema: dict[str, Any]) -> None:
    """Validate ``instance`` against ``schema`` without retrieving any referenced schema.

    A ``$ref`` that points inside the schema, or at a standard JSON Schema meta-schema, resolves as usual; any other
    reference, and a schema that recurses without end, raise ``jsonschema.ValidationError``.
    """
    try:
        jsonschema.validate(instance, schema, registry=_PAYLOAD_SCHEMA_REGISTRY)
    except referencing.exceptions.Unresolvable as e:
        raise jsonschema.ValidationError(f"the schema refers to a schema that is not available: {e.ref}") from e
    except RecursionError as e:
        raise jsonschema.ValidationError("the schema refers to itself without end") from e


@dataclass
class HardenedRunState:
    """Real-time state of an in-progress ``execute_hardened`` run.

    Outer callers (``subtask_worker._process_subtask``,
    ``tools.py::spawn_task`` inline path) construct one of these and pass
    it via the ``state=`` kwarg. The executor mutates it in-place at every
    attempt boundary so that — when the outer ``asyncio.wait_for`` fires
    a timeout and ``execute_hardened``'s in-flight attempt is cancelled —
    the outer caller can read accurate ``attempts``/token counts to
    persist the row and emit the ``subtask_outcome`` event.

    Without this side channel, the outer timeout handler had no way to
    know how many attempts the executor consumed, and used a hardcoded
    ``attempts=1`` that was wrong whenever attempt 2 was in progress.
    """

    attempts: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls_made: int = 0
    last_payload: dict[str, Any] | None = None


# F061 PR-3: structured outcome event for /dashboard/subtasks. Emitted via
# the EventBus to nous_system.events. Schema mirrors spec mechanism 10.
SUBTASK_OUTCOME_EVENT_TYPE = "subtask_outcome"


async def emit_outcome_event(
    bus,
    subtask,
    last_result: ValidationResult,
    last_payload: dict | None,
    *,
    settings,
    duration_ms: int | None = None,
    attempts: int | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    tool_calls_made: int | None = None,
) -> None:
    """Emit a ``subtask_outcome`` event via the EventBus.

    Per silent-failure spec review P1.5: the entire body is wrapped in
    try/except + ``logger.exception``. Without inner error handling,
    fire-and-forget ``asyncio.create_task`` would silently drop the
    telemetry event on any DB / event-bus failure — recreating the exact
    silent-failure pattern F061 exists to eliminate.
    """
    if not settings.subtask_outcome_persistence_enabled:
        return
    if bus is None:
        return
    try:
        from nous.events import Event

        data: dict[str, Any] = {
            "subtask_id": str(subtask.id),
            "agent_id": getattr(subtask, "agent_id", None),
            "frame_type": getattr(subtask, "frame_type", None),
            "final_outcome": last_result.outcome,
            "ok": last_result.ok,
            "validator_reason": (
                last_result.reason if not last_result.ok else None
            ),
            "attempts": attempts,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "tool_calls_made": tool_calls_made,
            "duration_ms": duration_ms,
            "dag_node_id": (
                str(subtask.dag_node_id)
                if getattr(subtask, "dag_node_id", None) is not None
                else None
            ),
        }
        await bus.emit(Event(
            type=SUBTASK_OUTCOME_EVENT_TYPE,
            agent_id=getattr(subtask, "agent_id", "") or settings.agent_id,
            session_id=f"subtask-{subtask.id.hex[:8]}",
            data=data,
        ))
    except Exception:
        logger.exception(
            "Failed to emit %s event for subtask %s",
            SUBTASK_OUTCOME_EVENT_TYPE, subtask.id.hex[:8],
        )


# Caller is responsible for ``end_conversation``; we just persist + emit telemetry.
EmitEventCallback = Callable[..., Awaitable[None]] | None
NotifyCallback = Callable[..., Awaitable[None]] | None


WATCH_FAILURES = 3  # reads in a row that may fail while a timed team task runs


async def _timed_turn(subtasks, run_id, run_turn, **kwargs):
    """Watch the whole turn, including a model wait or foreground command. Cancellation kills its process group.
    A few reads in a row may fail, as in the sandbox's own watch: one bad moment must not cost hours of work."""
    failures = 0

    async def check():
        nonlocal failures
        try:
            async with asyncio.timeout(5):
                active = await subtasks.team_run_active(run_id)
        except Exception as exc:
            failures += 1
            logger.warning("A timed team task was not checked (%s)", type(exc).__name__)
            if failures >= WATCH_FAILURES:
                raise team_task.TeamTaskError("The task's permission could not be checked.") from exc
            return
        failures = 0
        if not active:
            raise team_task.TeamTaskError("The task or goal stopped, or its approval ended.")

    await check()
    running = asyncio.create_task(run_turn(**kwargs))
    try:
        while True:
            done, _ = await asyncio.wait({running}, timeout=5)
            if done:
                return running.result()
            await check()
    finally:
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


@resource_link_scope()  # every attempt's turn joins it, so the links are still known when the outcome is written
async def execute_hardened(
    subtask,
    session_id: str,
    *,
    runner,
    heart,
    settings,
    emit_event: EmitEventCallback = None,
    notify_telegram: NotifyCallback = None,
    state: HardenedRunState | None = None,
) -> tuple[str, ValidationResult]:
    """Run a subtask under the F061 contract.

    Returns ``(final_text, last_result)``. ``final_text`` is the report
    summary on success, the validator reason on failure, or the blocked
    reason on incomplete_blocked.
    """
    max_attempts: int = settings.subtask_max_attempts
    # F092.2 (codex P1): a row may cap its own attempts via metadata.
    # Agent-action subtasks set 1: a validation retry re-runs the WHOLE
    # objective, so a first attempt that performed the action's external
    # side effects but emitted a malformed final report would replay
    # those side effects — one tap must never execute twice. Clamped by
    # the global setting; never raises it.
    _row_cap = (getattr(subtask, "metadata_", None) or {}).get("max_attempts")
    if isinstance(_row_cap, int) and _row_cap >= 1:
        max_attempts = min(max_attempts, _row_cap)
    min_summary: int = settings.subtask_report_min_summary_chars

    collector = SubtaskReportCollector()
    # F062: when the row has a payload_schema AND the flag is on, expose
    # the optional `payload` property on submit_final_report so the model
    # can transport its typed payload through the tool-use round trip.
    # Otherwise stay byte-identical to F061's fail-closed schema. ``getattr``
    # with default=False keeps test-fixture SimpleNamespace settings working
    # (they don't carry the new flag) and prevents AttributeError on any
    # custom Settings subclass that omits the field.
    _payload_property_enabled = (
        getattr(settings, "subtask_payload_schema_enabled", False)
        and getattr(subtask, "payload_schema", None) is not None
    )
    run_context = ExecutionContext.for_subtask(subtask, session_id)
    run_meta = getattr(subtask, "metadata_", None) or {}
    review_schema = run_meta.get(team_task.REVIEW_SCHEMA_KEY) if run_context.review else None
    typed_review = isinstance(review_schema, dict)
    fix_schema = run_meta.get(FIX_SCHEMA_KEY) if FIX_KEY in run_meta else None  # none on a run started before it was
    typed_fix = isinstance(fix_schema, dict)
    extra_tools: dict[str, tuple[dict, Callable]] = {
        "submit_final_report": (
            build_typed_report_schema("review", review_schema)
            if typed_review
            else build_typed_report_schema("payload", fix_schema)
            if typed_fix
            else build_submit_final_report_schema(_payload_property_enabled),
            make_submit_final_report_executor(
                collector,
                _fix_check(min_summary)
                if typed_fix
                else _report_check(run_context, typed=typed_review, min_summary_chars=min_summary),
            ),
        ),
    }
    member = run_context.team_task is not None and not run_context.review and not typed_fix
    if member:
        team_handoff.schema(extra_tools["submit_final_report"][0])
    member_details = {}
    output_format = subtask.output_format or (_FIX_OUTPUT_FORMAT if typed_fix else None)
    success_criteria = subtask.success_criteria
    # F062: pass caller-supplied payload_schema only when the flag is on.
    # The settings gate is enforced again at validation time; this gate keeps
    # the prompt clean when the executor is invoked with a stale row that
    # already has payload_schema set but the operator has since disabled
    # the flag. ``getattr`` keeps SimpleNamespace test fixtures working.
    payload_schema_for_prompt = (
        getattr(subtask, "payload_schema", None)
        if getattr(settings, "subtask_payload_schema_enabled", False)
        else None
    )
    system_prefix = build_subtask_prefix(
        subtask.task,
        subtask.frame_type,
        output_format=output_format,
        success_criteria=success_criteria,
        hardening_enabled=True,
        payload_schema=payload_schema_for_prompt,
    )
    # F123: the row's worker options (a persona, a tool list). A row whose options cannot be honoured runs no
    # attempt: it ends errored, with the reason.
    not_run: str | None = None
    options_block = team_block = ""
    team_images: list[dict] = []  # the image inputs of a team task, for its first message
    try:
        options_block = await worker_options.worker_block(heart, settings, subtask)
        # A team task's run: unless what it was given is what was checked, it runs no attempt either.
        stamp = ExecutionContext.for_subtask(subtask, session_id)
        if stamp.worker_tools and hasattr(type(runner), "missing_worker_tools"):
            missing = runner.missing_worker_tools(stamp, subtask.frame_type or "task")
            if missing:
                options_block += "\nUnavailable on this run: " + ", ".join(sorted(missing))
        if stamp.solo_box is not None:
            team_block = await team_task.start_solo_box(stamp.solo_box)
        else:
            team_block = await team_task.run_block(settings, subtask, stamp.team_task, team_images)
    except (worker_options.WorkerOptionsError, team_task.TeamTaskError) as exc:
        not_run = str(exc)
        logger.warning("Subtask %s: %s", subtask.id.hex[:8], exc)
    for added in (options_block, team_block):
        if added:
            system_prefix += "\n\n" + added

    from nous.handlers.job_lessons import job_lessons_block

    block = await job_lessons_block(heart, settings, subtask)
    if block:
        system_prefix += "\n\n" + block

    user_message = subtask.task
    last_payload: dict[str, Any] | None = None
    # Initialize to a sentinel so _persist_outcome never sees None — addresses
    # the silent-failure review's P1.3 (AttributeError-masking-real-error).
    last_result: ValidationResult = ValidationResult.failed(
        "errored", not_run or "no attempts ran",
    )
    if not_run is not None:
        max_attempts = 0
    # The first task of a team's session runs no model: its coordinator plans the session (charter.TEAM_LINE), so the
    # task only opens the session, with a fixed result marked synthetic (it never closes a plan step: goals.evidence).
    meta = getattr(subtask, "metadata_", None) or {}
    synthetic = not_run is None and team_task.PLANNING_KEY in meta
    if synthetic:
        max_attempts = 0
        summary = f"Team session {meta.get('goal_session', '?')} started. No work has run in this session."
        last_result = ValidationResult.passed(SubtaskReport(summary=summary))
    # F061 PR-3 round 4: HardenedRunState side channel. Outer caller
    # mutates ``state`` in-place at every attempt boundary so that on
    # outer wait_for timeout the timeout handler can read accurate
    # attempts/token counts (it has no other access to local state in
    # this coroutine after CancelledError).
    if state is None:
        state = HardenedRunState()
    # Caller is expected to pass a fresh state (or None); we don't reset
    # so the outer timeout handler can pre-seed values for testing or
    # for resumed executions in a future PR.
    total_in = state.tokens_in
    total_out = state.tokens_out
    total_calls = state.tool_calls_made
    attempt = state.attempts  # 0 if fresh
    # F062: tri-state — None when no schema check ran, True/False otherwise.
    # Reset at the start of EVERY attempt (Codex round-6 P2) so a False
    # from attempt 1 cannot leak into a later runtime-error outcome —
    # otherwise the persisted row would carry final_outcome='errored' with
    # payload_schema_valid=False, contradictory state for telemetry.
    payload_schema_valid: bool | None = None
    started_monotonic = time.monotonic()

    force_tool = (
        "submit_final_report"
        if settings.subtask_force_tool_on_penultimate
        else None
    )

    # A team's run: its token cap, whether it was stopped, and what its calls cost as they return.
    context = ExecutionContext.for_subtask(subtask, session_id)
    team_run = _team_run(subtask, heart, context.team_task)
    max_tool_calls = settings.subtask_tool_call_limit
    minutes = team_task.assigned_minutes(subtask)
    if context.box is not None or minutes:
        started = subtask.started_at or datetime.now(UTC)
        limit = team_task.run_seconds(subtask, settings)
        end = started.timestamp() + limit
        context = replace(context, box_warn_at=end - (900 if minutes else 600))
        if minutes:
            team_run["cap_evidence"].report_at = end - team_task.report_seconds(subtask)
    if context.box is not None or context.review or minutes:
        duration = minutes or 60
        max_tool_calls = max(max_tool_calls, (team_task.BOX_CALLS * duration + 59) // 60)
        team_run["max_rounds"] = max(settings.max_turns, (team_task.BOX_ROUNDS * duration + 59) // 60)
    spent: dict[str, int] = {}

    outputs = context.box if not_run is None and "box_keep" in (context.worker_tools or ()) else None
    cancelled = False
    partial_cap = False
    try:
        for attempt in range(1, max_attempts + 1):
            # Mirror to state BEFORE the attempt runs so an outer wait_for
            # timeout that fires during the run still sees attempt=N.
            state.attempts = attempt
            collector.reset()
            if attempt > 1 and (evidence := team_run.get("cap_evidence")):
                # A retry starts a fresh conversation. Replay the current corrections once.
                evidence.corrections.clear()
                evidence.corrections_seen = 0
                evidence.plain_answer = ""
                evidence.stopped_by = ""
            # F062 (Codex round-6 P2): reset per-attempt so a False from
            # the prior attempt cannot leak into a later non-schema
            # terminal outcome (e.g. attempt 1 schema-mismatch, attempt 2
            # API exception → row would otherwise be persisted with
            # final_outcome='errored' AND payload_schema_valid=False).
            payload_schema_valid = None
            if team_run:
                spent = {"input_tokens": 0, "output_tokens": 0, "tool_calls": 0}
            try:
                run_turn = runner.run_turn
                if minutes:
                    run_turn = functools.partial(_timed_turn, heart.subtasks, subtask.id, run_turn)
                response_text, _ctx, usage = await run_turn(
                    session_id=session_id,
                    user_message=user_message,
                    agent_id=settings.agent_id,
                    system_prompt_prefix=system_prefix,
                    skip_episode=True,
                    is_subtask=True,
                    max_tool_calls=max_tool_calls,
                    model_override=subtask.model or settings.background_model,
                    is_background=True,
                    extra_tools=extra_tools,
                    force_tool_on_penultimate=force_tool,
                    # F064.1: plumb dag_node_id through the hardened path
                    # too — without this, F064.1 stall pings never fire
                    # in production where subtask_hardening_enabled=true.
                    # @codex P1 on 2399032: only the legacy _execute_legacy
                    # path was carrying dag_node_id previously.
                    dag_node_id=getattr(subtask, "dag_node_id", None),
                    context=context,  # harness Phase 1a
                    **({"first_images": team_images} if team_images else {}),
                    **({**team_run, "usage_out": spent} if team_run else {}),
                )
            except asyncio.CancelledError:
                # F061 PR-3 Codex review P1: do NOT classify CancelledError
                # as final_outcome="cancelled" inside this finally — both
                # worker and inline call sites wrap us in asyncio.wait_for
                # which converts a normal timeout into CancelledError before
                # re-raising as TimeoutError. If we persist+emit "cancelled"
                # here, the outer caller's TimeoutError branch will then
                # overwrite the DB row with "timed_out" but the EVENT row
                # is already locked in as "cancelled" — events disagree
                # with the DB. Instead: preserve last_result (sentinel or
                # prior-attempt value), let the finally write that, and
                # re-raise. The outer caller decides whether this was a
                # timeout (writes "timed_out") or a real shutdown cancel
                # (F049's reclaim_stale handles the orphaned "running" row).
                cancelled = True
                state.tokens_in += spent.get("input_tokens", 0)
                state.tokens_out += spent.get("output_tokens", 0)
                state.tool_calls_made += spent.get("tool_calls", 0)
                raise
            except Exception as exc:
                error_msg = f"{type(exc).__name__}: {exc}"
                logger.exception(
                    "Subtask %s attempt %d errored", subtask.id.hex[:8], attempt,
                )
                total_in += spent.get("input_tokens", 0)
                total_out += spent.get("output_tokens", 0)
                total_calls += spent.get("tool_calls", 0)
                last_result = ValidationResult.failed("errored", error_msg)
                break

            total_in += usage.get("input_tokens", 0)
            total_out += usage.get("output_tokens", 0)
            total_calls += usage.get("tool_calls", 0)
            # Mirror cumulative counts after each successful API call.
            state.tokens_in = total_in
            state.tokens_out = total_out
            state.tool_calls_made = total_calls

            # A helper may have been cancelled during the last model call or between rounds.
            # Its terminal row owns the outcome. Do not retry a missing report.
            if meta.get("helper") and await team_run["stop_check"]():
                last_result = ValidationResult.failed("cancelled", "The helper was cancelled.")
                last_payload = None
                break
            last_payload = collector.get()
            prose = False
            if member:
                last_payload, member_details = team_handoff.collect(last_payload)
                evidence = team_run.get("cap_evidence")
                if last_payload is None and evidence and evidence.plain_answer and not _payload_property_enabled:
                    prose = True
                    last_payload = {"summary": evidence.plain_answer}
            state.last_payload = last_payload
            # F062: payload field is only accepted when BOTH the global
            # flag is on AND the row was spawned with a payload_schema.
            # Otherwise the runner's extra_tools dispatch would let a model-
            # emitted payload through with no runtime validation, breaking
            # the typed-contract guarantee (Codex round-13 P2).
            _f062_payload_accepted = (
                getattr(settings, "subtask_payload_schema_enabled", False)
                and getattr(subtask, "payload_schema", None) is not None
            )
            last_result = validate_report(
                last_payload,
                min_summary_chars=1 if prose else min_summary,
                payload_accepted=_f062_payload_accepted or typed_fix,
                review_accepted=typed_review,
            )

            if prose and last_result.ok:
                reason = "The member sent text without a final report. Check the partial work."
                last_payload.update(incomplete=True, blocked_reason=reason)
                member_details = {"status": "partial"}
                last_result = ValidationResult.incomplete(reason, SubtaskReport(**last_payload))

            # F062: post-structural-validation JSON Schema check on the
            # optional `payload` field of the report. Fires only when
            # (a) F061's structural validator just returned ok, (b) the
            # F062 master flag is on, and (c) the caller supplied a
            # payload_schema at spawn_sync time. Failure rewrites
            # last_result to validation_failed so F061's existing retry
            # loop handles it identically to a structural failure —
            # status-mirrors-final_outcome invariant preserved.
            if (
                last_result.ok
                and getattr(settings, "subtask_payload_schema_enabled", False)
                and getattr(subtask, "payload_schema", None) is not None
            ):
                # Codex round-4 P1: tool-call arguments are already parsed by
                # the runner into native Python values. Calling json.loads on
                # a string payload like "hello" (valid for {"type":"string"})
                # would mis-fire as JSONDecodeError and force validation_failed
                # on a legitimately schema-valid string/scalar value. Always
                # validate the raw Python value directly.
                #
                # Codex round-7 P1: distinguish "model omitted the payload
                # key entirely" from "model included payload: null". For
                # schemas that allow null, .get returns None either way and
                # validation would silently pass on a missing field that the
                # F062 contract says is required. Require explicit presence
                # of the key when a payload_schema is supplied.
                _last = last_payload or {}
                if "payload" not in _last:
                    logger.warning(
                        "Subtask %s attempt %d submit_final_report omitted "
                        "required `payload` field (payload_schema was set)",
                        subtask.id.hex[:8], attempt,
                    )
                    last_result = ValidationResult.failed(
                        "validation_failed",
                        "payload field missing from submit_final_report "
                        "(required when payload_schema is supplied)",
                    )
                    payload_schema_valid = False
                    # Drop through to the existing retry/break logic below.
                    if (
                        attempt < max_attempts
                        and last_result.outcome in {"incomplete_no_terminal", "validation_failed"}
                    ):
                        user_message = _build_retry_message(
                            subtask.task, last_payload, last_result.reason,
                            min_summary_chars=min_summary,
                        )
                        continue
                    break

                raw_payload = _last["payload"]
                try:
                    validate_payload(raw_payload, subtask.payload_schema)
                    payload_schema_valid = True
                except jsonschema.ValidationError as e:
                    logger.warning(
                        "Subtask %s attempt %d payload schema mismatch: %s",
                        subtask.id.hex[:8], attempt, e,
                    )
                    last_result = ValidationResult.failed(
                        "validation_failed",
                        f"payload schema mismatch: {e}",
                    )
                    payload_schema_valid = False
                except jsonschema.SchemaError as e:
                    # Codex round-6 P2: malformed caller schema raises
                    # SchemaError, not ValidationError. Map to validation_failed
                    # too so spawn_sync callers see a deterministic outcome
                    # rather than the exception escaping into the generic
                    # "errored" path.
                    logger.warning(
                        "Subtask %s attempt %d caller-supplied payload_schema is malformed: %s",
                        subtask.id.hex[:8], attempt, e,
                    )
                    last_result = ValidationResult.failed(
                        "validation_failed",
                        f"payload_schema is malformed: {e}",
                    )
                    payload_schema_valid = False

            if minutes and team_run["cap_evidence"].stopped_by:
                break  # the closing report used the last round of this assignment
            if last_result.ok or last_result.outcome == "incomplete_blocked":
                break
            if (
                attempt < max_attempts
                and last_result.outcome in {"incomplete_no_terminal", "validation_failed"}
            ):
                logger.warning(
                    "Subtask %s attempt %d rejected (%s: %s); retrying",
                    subtask.id.hex[:8], attempt, last_result.outcome, last_result.reason,
                )
                user_message = _build_retry_message(
                    subtask.task, last_payload, last_result.reason,
                    min_summary_chars=min_summary,
                )
                continue
            # Either out of attempts or non-recoverable outcome — exit.
            break
    except (Exception, asyncio.CancelledError):
        if outputs is not None:
            await team_task.finish_box(outputs, subtask.id)
        raise
    else:
        try:
            if outputs is not None:
                await team_task.finish_box(outputs, subtask.id)
            evidence = team_run.get("cap_evidence")
            if (evidence and evidence.stopped_at is not None and last_result.outcome == "incomplete_blocked"
                    and member_details.get("status") != "question" and last_result.report):
                task = context.team_task
                files = await asyncio.to_thread(team_task.task_files, settings.workspace_dir, task.root_id, task.n)
                facts = evidence.report(total_in + total_out, files)  # what the member's own words may leave out
                member_details = {
                    **{key: facts[key] for key in ("files", "tokens", "cap", "calls")},
                    **member_details,
                    "status": "partial",
                }
                partial_cap = True
                last_result = ValidationResult.incomplete(team_task.PARTIAL_CAP, last_result.report)
            if (evidence and evidence.stopped_at is not None and not last_result.ok
                    and last_result.outcome != "incomplete_blocked"):
                task = context.team_task
                files = await asyncio.to_thread(team_task.task_files, settings.workspace_dir, task.root_id, task.n)
                last_payload = evidence.report(total_in + total_out, files)
                last_result = ValidationResult.incomplete(
                    team_task.PARTIAL_CAP,
                    SubtaskReport(
                        summary=last_payload["summary"], incomplete=True, blocked_reason=team_task.PARTIAL_CAP
                    ),
                )
                member_details = {**last_payload, "status": "partial"}
                partial_cap = True
                state.last_payload = last_payload
            if minutes and evidence.stopped_by and not last_result.ok:
                reason = f"Task limit reached ({evidence.stopped_by})."
                report = last_result.report or SubtaskReport(summary=evidence.text or last_result.reason or reason)
                report = report.model_copy(update={
                    "summary": f"{reason} {report.summary}",
                    "blocked_reason": f"{reason} {report.blocked_reason}".strip(),
                    "incomplete": True,
                })
                last_result = ValidationResult.incomplete(team_task.PARTIAL_CAP if partial_cap else reason, report)
            if evidence and evidence.stopped_by and last_result.outcome == "incomplete_blocked":
                member_details["stopped_by"] = evidence.stopped_by
        except asyncio.CancelledError:
            # The worker's timeout can arrive while an otherwise finished run is collecting its files.
            cancelled = True
            raise
    finally:
        # Skip persist+emit on CancelledError. The outer caller wraps us in
        # asyncio.wait_for and decides the correct final_outcome:
        #   - wait_for timeout → outer catches TimeoutError → writes
        #     final_outcome="timed_out" itself
        #   - pure shutdown cancel → F049's reclaim_stale puts the orphaned
        #     "running" row back to "pending" for retry on next worker boot
        # Persisting from inside this finally on CancelledError would race
        # with the outer caller's overwrite (DB ends up correct but the
        # event is locked at the WRONG outcome — telemetry desyncs from DB).
        if not cancelled:
            # F113 fixed finish checks: computed synchronously (no await) and written with the outcome.
            finish_patch = None
            if (
                not synthetic
                and finish_checks.finish_checks_mode_of(settings) != "off"
                and last_result.ok
                and last_result.report is not None
            ):
                finish_patch = _finish_patch(subtask, session_id, last_result.report, runner=runner, settings=settings)
            try:
                await asyncio.shield(_persist_outcome(
                    heart,
                    subtask,
                    last_result,
                    last_payload,
                    attempts=attempt or 1,
                    tokens_in=total_in,
                    tokens_out=total_out,
                    tool_calls_made=total_calls,
                    payload_schema_valid=payload_schema_valid,
                    finish_patch=finish_patch,
                    synthetic=synthetic,
                    partial_cap=partial_cap,
                    member_details=member_details,
                ))
            except asyncio.CancelledError:
                # F061 PR-3 silent-failure review P1.1: CancelledError
                # derives from BaseException, not Exception, so the bare
                # ``except Exception`` would NOT catch it — and the
                # subsequent emit_event call would be skipped. Catch
                # explicitly, log loudly, then re-raise so cancellation
                # actually terminates the worker.
                logger.warning(
                    "Subtask %s _persist_outcome cancelled mid-finally "
                    "(shield preserves the inner Task; emit_event will "
                    "NOT run; downstream telemetry consumers may miss "
                    "this row's subtask_outcome event)",
                    subtask.id.hex[:8],
                )
                raise
            except Exception:
                logger.exception(
                    "Subtask %s _persist_outcome failed in finally",
                    subtask.id.hex[:8],
                )
            else:
                # F113 Phase A (shadow): only once the row is written, and
                # synchronous, so it adds no await (no cancellation point)
                # anywhere in this finally.
                if last_result.ok and last_result.report is not None and not synthetic:
                    _check_report_claims(
                        subtask, session_id, last_result.report,
                        runner=runner, settings=settings,
                    )
                    _submit_report_to_outside_judge(subtask, settings)

            duration_ms = int((time.monotonic() - started_monotonic) * 1000)
            if emit_event:
                try:
                    await asyncio.shield(emit_event(
                        subtask, last_result, last_payload,
                        duration_ms=duration_ms,
                        attempts=attempt or 1,
                        tokens_in=total_in,
                        tokens_out=total_out,
                        tool_calls_made=total_calls,
                    ))
                except asyncio.CancelledError:
                    logger.warning(
                        "Subtask %s emit_event cancelled mid-finally",
                        subtask.id.hex[:8],
                    )
                    raise
                except Exception:
                    logger.exception(
                        "Subtask %s emit_event failed in finally",
                        subtask.id.hex[:8],
                    )
        else:
            logger.info(
                "Subtask %s cancelled during execution; outer caller "
                "(asyncio.wait_for) will classify the final outcome and "
                "emit the subtask_outcome event using state=HardenedRunState",
                subtask.id.hex[:8],
            )
    if notify_telegram and last_result.outcome != "cancelled":
        try:
            # Normalized here too: the notification is an emission of the
            # report, and must not show a forged confidence_reported either.
            await notify_telegram(
                subtask, last_result,
                _normalized_report_payload(last_result, last_payload),
            )
        except Exception:  # pragma: no cover — defensive
            logger.exception(
                "Subtask %s notify_telegram failed", subtask.id.hex[:8],
            )

    if last_result.ok and last_result.report is not None:
        final_text = last_result.report.summary
    elif last_result.outcome == "incomplete_blocked":
        final_text = (
            (last_result.report.summary if last_result.report else "")
            or last_result.reason
        )
    else:
        final_text = (last_payload or {}).get("summary", "") or last_result.reason

    return final_text, last_result



def _report_check(
    context: ExecutionContext, *, typed: bool = False, min_summary_chars: int = 1
) -> Callable[[dict[str, Any]], Any] | None:
    """A review role's run: its report's check before it is locked (``review_runs.report_problem``); None otherwise.
    ``typed``: its envelope is the ``review`` field, so nothing pads its summary, and the limits the strict tool does
    not state are checked here too, while the role can still send the report again (its run has one attempt)."""
    task, hooks = context.team_task, team_task.review_hooks()
    if not context.review or hooks is None or task is None or not hasattr(task, "task_id"):
        return None
    check = functools.partial(hooks[1], task.task_id)
    if not typed:
        return check

    async def checked(report: dict[str, Any]) -> str | None:
        if report.get("review") is None:
            return "its `review` field is missing"
        result = validate_report(report, min_summary_chars=min_summary_chars, review_accepted=True)
        return result.reason if result.outcome == "validation_failed" else await check(report)

    return checked


# In place of the frame's: its lists (``findings[]``) and ``incomplete`` are not fields of a check's report.
_FIX_OUTPUT_FORMAT = (
    "The verdict in `payload` and a short `summary`. The report has no other field: what keeps you from finishing is a "
    "needs_owner verdict, not `incomplete`."
)


def _fix_check(min_summary_chars: int) -> Callable[[dict[str, Any]], Any]:
    """A job check's run with a typed verdict: what the strict tool does not hold it to (the summary's and the
    instructions' limits, an empty field), checked while the run can still send the report again."""
    from nous.handlers.job_fixes import MAX_NEW_INSTRUCTIONS_CHARS, checked_verdict

    async def checked(report: dict[str, Any]) -> str | None:
        if checked_verdict(report.get("payload")) is None:
            return (
                "its `payload` is not one of the verdicts with every field filled in, and new_instructions of at most "
                f"{MAX_NEW_INSTRUCTIONS_CHARS} characters"
            )
        result = validate_report(report, min_summary_chars=min_summary_chars, payload_accepted=True)
        return result.reason if result.outcome == "validation_failed" else None

    return checked


def _team_run(subtask, heart, task: team_task.TeamTask | None) -> dict[str, Any]:
    """What ``run_turn`` is given for a run of the team task ``task``: its token cap, and whether its row says it was
    ended meanwhile. A foreground helper shares the run poll and receives corrections too."""
    if task is None and not (getattr(subtask, "metadata_", None) or {}).get("helper"):
        return {}

    evidence = team_task.CapEvidence()

    async def stopped() -> bool:
        try:
            row = await heart.subtasks.get(subtask.id)
        except Exception as exc:  # a row that cannot be read is not an end
            logger.warning("Subtask %s: its row was not read (%s)", subtask.id.hex[:8], type(exc).__name__)
            return False
        if row is not None and row.status not in ("pending", "running"):
            return True
        from nous.heart.subtasks import corrections

        notes = corrections(row)
        evidence.corrections.extend(notes[evidence.corrections_seen:])
        evidence.corrections_seen = len(notes)
        return False

    async def extend(current: int, evidence: team_task.CapEvidence) -> int | None:
        try:
            return await team_task.extend_task(task, subtask.id, current, evidence)
        except Exception:
            logger.exception("Could not check the extension for task %s", task.task_id)
            return None

    if task is None:
        return {"stop_check": stopped, "cap_evidence": evidence}
    return {"token_cap": task.cap, "stop_check": stopped, "extend_cap": extend, "cap_evidence": evidence}


def _report_check_mode(settings) -> str | None:
    """The claim-verification mode a validated report is checked in (F113), or None when the check is off.

    Mirrors ``ContinuationRunner._reports_mode`` (nous/handlers/continuation_runner.py),
    the continuation's report check, condition for condition; a test holds the
    two equal. ``getattr`` with False keeps settings namespaces without these
    fields (test fixtures) off.
    """
    if not (
        getattr(settings, "claim_verification_enabled", False)
        and getattr(settings, "claim_verification_reports_enabled", False)
        and getattr(settings, "execution_ledger_enabled", False)
        and getattr(settings, "execution_ledger_persist_enabled", False)
    ):
        return None
    return settings.claim_verification_mode


# How much of a report the shadow claim check reads (summary first). The check
# runs on the event loop and its cost is claims x recorded calls, so this cap
# bounds the claims, not the time: an ordinary report takes under 0.1 s, one
# packed with claims after hundreds of calls can still take over a second.
_REPORT_CHECK_MAX_CHARS = 2000


def _check_report_claims(
    subtask,
    session_id: str,
    report: SubtaskReport,
    *,
    runner,
    settings,
) -> None:
    """F113 Phase A (shadow): check a validated report's claims against its session's calls.

    Runs the regex ``verify_report`` over the summary and findings with the
    session's ledger as evidence, and has the runner write one
    ``subtask_report_claim_check`` event. Changes nothing else: no outcome,
    score, prompt or text. Synchronous, so the caller adds no await by
    calling it. Skipped when the check is off (``_report_check_mode``) and for
    a subtask in a shared session (``metadata.session_id``, e.g. a scheduled
    one), whose event nothing would attribute to this task. Any error is
    logged at WARNING by name only and swallowed.
    """
    try:
        if _report_check_mode(settings) is None:
            return
        meta = getattr(subtask, "metadata_", None)
        if isinstance(meta, dict) and meta.get("session_id"):
            return
        # The scorer's own rule for whose session this is: any other id is shared.
        if session_id != f"subtask-{subtask.id.hex[:8]}":
            return
        text = "\n".join([report.summary, *report.findings])[:_REPORT_CHECK_MAX_CHARS]
        verifier = ClaimVerifier(runner_path=runner_path(settings.workspace_dir))
        # False: this executor saw no cancel (an asyncio cancel never reaches
        # the check, and an owner's cancel of the running row is not visible here).
        result = verifier.verify_report(
            text, runner.session_evidence(session_id), cancelled=False,
        )
        runner.log_report_claim_check(session_id, result, subtask_id=str(subtask.id))
    except Exception as exc:
        logger.warning(
            "F113: the report claim check of subtask %s failed (%s)",
            subtask.id.hex[:8], type(exc).__name__,
        )


def _submit_report_to_outside_judge(subtask, settings) -> None:
    """F118 (shadow): hand a validated report, once its completed row is written, to the outside judge.

    Only with ``NOUS_OUTSIDE_JUDGE_REPORTS_ENABLED`` and a judge running (``nous.judge.current()``, built only in
    shadow). Hands over the task's id and the time; the judge reads the task's row and its calls later, and judges
    only a task whose row says it finished as completed. Synchronous (a queue put), so the caller adds no await and
    no delay; it never reads or changes the row, the outcome, the event or the notification. Any error is logged at
    WARNING by its class name only and swallowed. ``getattr`` with False keeps settings without the field off.
    """
    if not getattr(settings, "outside_judge_reports_enabled", False):
        return
    try:
        service = outside_judge.current()
        if service is not None:
            service.submit_report(subtask.id, claimed_at=datetime.now(UTC))
    except Exception as exc:
        logger.warning(
            "F118: the report of subtask %s was not handed to the outside judge (%s)",
            subtask.id.hex[:8], type(exc).__name__,
        )


def _finish_patch(
    subtask,
    session_id: str,
    report: SubtaskReport,
    *,
    runner,
    settings,
) -> dict[str, Any]:
    """F113 fixed finish checks: the ``finish_check`` record of a validated report.

    ``not_checked`` / ``shared_session`` for a subtask in a shared session (the rule of
    ``_check_report_claims``: its ledger holds other work's calls); ``not_checked`` / ``no_calls``
    when the execution ledger is off or the session recorded no call; otherwise the verdict of
    ``finish_checks.evaluate`` over the summary and findings. Synchronous, so the caller adds no
    await. Never raises: an error is logged at WARNING by its class name only and recorded as
    ``not_checked`` / ``check_error``.
    """
    try:
        meta = getattr(subtask, "metadata_", None)
        if (isinstance(meta, dict) and meta.get("session_id")) or session_id != f"subtask-{subtask.id.hex[:8]}":
            verdict = finish_checks.FinishVerdict("not_checked", why="shared_session")
        else:
            evidence = (
                runner.session_evidence(session_id) if getattr(settings, "execution_ledger_enabled", False) else []
            )
            if not evidence:
                verdict = finish_checks.FinishVerdict("not_checked", why="no_calls")
            else:
                verdict = finish_checks.evaluate(
                    "\n".join([report.summary, *report.findings]),
                    evidence,
                    settings.workspace_dir,
                    finish_checks.fs_exists,
                )
    except Exception as exc:
        logger.warning(
            "F113: the finish checks of subtask %s failed (%s)",
            subtask.id.hex[:8],
            type(exc).__name__,
        )
        verdict = finish_checks.FinishVerdict("not_checked", why="check_error")
    return finish_checks.record_of(verdict, finish_checks.finish_checks_mode_of(settings))


def _build_retry_message(
    task: str,
    prior_payload: dict | None,
    reason: str,
    *,
    min_summary_chars: int,
) -> str:
    """Plain prose retry message — NEVER embedded JSON.

    Per silent-failure review P2.1: ``json.dumps(payload)[:2000]`` produces
    malformed JSON at truncation, confusing the model. Build a concise prose
    summary instead, hard-capped at 2000 chars to bound token spend.

    Defensive ``str(...)`` wraps because ``prior_payload`` is the RAW payload
    that just failed schema validation — it may contain non-string types
    (e.g., ``{"summary": 42, ...}``). Slicing an int raises ``TypeError``
    which would propagate out of execute_hardened and bypass _persist_outcome.

    Codex review (PR #421 commit c4d2396 follow-up): ``min_summary_chars``
    is now passed from the active runtime config rather than hardcoded so
    that operators raising ``NOUS_SUBTASK_REPORT_MIN_SUMMARY_CHARS`` don't
    cause the model to retry against a stale 50-char target and hit a
    guaranteed ``validation_failed`` outcome.

    The ``task`` parameter is reserved — current message focuses on the
    payload-level rejection. Task echoing is a future tuning option.
    """
    del task  # reserved for future task-echo behavior; see docstring.
    parts = [f"Your previous attempt was rejected: {reason}"]
    if prior_payload:
        prior_summary = str(prior_payload.get("summary") or "")[:300]
        prior_conf = prior_payload.get("confidence")
        if prior_summary:
            parts.append(f"Your previous summary (first 300 chars): {prior_summary}")
        if prior_conf is not None:
            parts.append(f"Your previous confidence: {prior_conf}")
    parts.append(
        f"Try again. You MUST call submit_final_report with a schema-valid "
        f"payload (summary >= {min_summary_chars} chars, no placeholder text, "
        f"confidence 0-1)."
    )
    msg = "\n\n".join(parts)
    return msg if len(msg) <= 2000 else msg[:1997] + "..."


def _normalized_report_payload(
    last_result: ValidationResult, last_payload: dict | None
) -> dict | None:
    """Return the report JSON to persist and emit, with provenance intact.

    The collector's raw payload is exactly what the model emitted, so it
    carries neither the derived ``confidence_reported`` flag nor any
    correction to a forged one. Persisting it verbatim meant a normal
    omitted-confidence report never recorded ``confidence_reported: false``,
    and a model that emitted ``confidence_reported: true`` had that forged
    value stored and emitted even though SubtaskReport had already overruled
    it in the validated copy — poisoning the very calibration signal the flag
    exists to protect.

    When validation produced a report, that model IS the normalized form, so
    dump it (``extra="forbid"`` means a successful validation saw no keys
    outside the model, making the dump lossless). Otherwise the payload was
    rejected, so keep it verbatim for debugging but strip the derived field
    so a rejected payload cannot smuggle it either.
    """
    if last_result.report is not None:
        return last_result.report.model_dump(mode="json")
    if last_payload is None:
        return None
    return {k: v for k, v in last_payload.items() if k != "confidence_reported"}


async def _persist_outcome(
    heart,
    subtask,
    last_result: ValidationResult,
    last_payload: dict | None,
    *,
    attempts: int,
    tokens_in: int,
    tokens_out: int,
    tool_calls_made: int,
    payload_schema_valid: bool | None = None,
    finish_patch: dict | None = None,
    synthetic: bool = False,
    partial_cap: bool = False,
    member_details: dict | None = None,
) -> None:
    """Map ValidationResult onto a heart.subtasks row update.

    ``finish_patch`` (F113) is the ``finish_check`` record; given, it is merged into the row's metadata
    by the same UPDATE as a completed outcome. None leaves ``complete``'s arguments as they were.
    ``synthetic``: the result is the harness's, not a run's; the row's metadata says so (``SYNTHETIC_KEY``).
    """
    if last_result.outcome == "cancelled":
        await heart.subtasks.record_cancelled_usage(
            subtask.id, attempts=attempts, tokens_in=tokens_in, tokens_out=tokens_out, tool_calls_made=tool_calls_made
        )
        return
    common = dict(
        attempts=attempts,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        tool_calls_made=tool_calls_made,
        report_jsonb=_normalized_report_payload(last_result, last_payload),
        payload_schema_valid=payload_schema_valid,
    )
    if member_details and last_result.report is not None:
        common["report_jsonb"].update(member_details)
    # The links the stored report repeats: the coordinator's turns and the team log mask them in their own copies.
    links = links_in([common["report_jsonb"], last_result.reason])
    patch: dict = {"resource_links": links} if links else {}
    if last_result.ok and last_result.report is not None:
        if finish_patch is not None:
            patch["finish_check"] = finish_patch
        if synthetic:
            patch[team_task.SYNTHETIC_KEY] = True
        await heart.subtasks.complete(
            subtask.id,
            last_result.report.summary,
            final_outcome="completed",
            **common,
            **({"metadata_patch": patch} if patch else {}),
        )
        return

    if partial_cap and last_payload is not None:
        patch["partial_cap"] = True
        if last_payload.get("synthesized"):
            patch["synthesized"] = True

    if last_result.outcome == "incomplete_blocked":
        # status='completed' (per spec mechanism 6) but final_outcome surfaces
        # the block. _format_subtask_results renders this as a separate
        # "Blocked Subtask" section. A DAG can park a permission blocker here.
        summary = (
            last_result.report.summary if last_result.report else last_result.reason
        )
        await heart.subtasks.complete(
            subtask.id,
            summary,
            final_outcome="incomplete_blocked",
            **common,
            **({"metadata_patch": patch} if patch else {}),
        )
        return

    # All remaining outcomes (incomplete_no_terminal, validation_failed,
    # errored, timed_out) → status='failed', error=reason.
    await heart.subtasks.fail(
        subtask.id,
        last_result.reason,
        final_outcome=last_result.outcome,
        **common,
    )
