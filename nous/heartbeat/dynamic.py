"""Dynamic heartbeat checks (F034.5).

Prompt-driven checks loaded from DB, running alongside permanent checks.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from croniter import croniter
from sqlalchemy import cast, func, insert, select, update
from sqlalchemy.dialects.postgresql import JSONB

from nous import undo_journal
from nous.api.execution_context import ExecutionContext, lineage_from_stamp
from nous.autonomy import tool_guard
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.dag.schemas import self_completion_blocked
from nous.handlers import schedule_guard
from nous.heartbeat import check_guard
from nous.heartbeat.registry import BaseCheck
from nous.heartbeat.schemas import CheckResult, Finding
from nous.tool_names import canonical_tool_names

if TYPE_CHECKING:
    from nous.api.runner import AgentRunner
    from nous.heartbeat.registry import CheckRegistry
    from nous.storage.database import Database

logger = logging.getLogger(__name__)


class DynamicCheckLimitReached(ValueError):
    """Raised when the max-concurrent dynamic-check count is reached.

    Audit DG-4 (review follow-up): a dedicated type (ValueError subclass for
    backward-compat) so the DAG orchestrator can DEFER a check node on this
    transient condition instead of failing it permanently — mirrors
    heart.subtasks.SubtaskQueueFull on the subtask path.
    """


class DynamicCheckCancelled(RuntimeError):
    """A check's in-flight run was cancelled because the check was disabled.

    ``by_sibling_run`` is True when the disable came from ANOTHER run of the
    same check disabling itself: that run is the check's final run and owns
    the outcome, so this cancelled sibling must not be reported as a failed
    final run (codex P2, PR #656).
    """

    def __init__(self, message: str, *, by_sibling_run: bool = False) -> None:
        super().__init__(message)
        self.by_sibling_run = by_sibling_run


# The check-run task that owns the current task (and every task it spawns,
# since create_task copies the context). Lets a check disable ITSELF from a
# tool call without cancelling the very run that is making the call.
_CURRENT_CHECK_RUN: contextvars.ContextVar[asyncio.Task | None] = contextvars.ContextVar(
    "nous_current_check_run", default=None
)

# Per-run outcome slot set by the heartbeat runner around ``check.run()``.
# run() records ``final_run`` (did THIS run disable its own check) before it
# gives up ownership of its task, so the runner never infers it from the live
# ``_self_disabled`` flag after an await.
RUN_OUTCOME: contextvars.ContextVar[dict[str, bool] | None] = contextvars.ContextVar(
    "nous_check_run_outcome", default=None
)

# Tools allowed for dynamic checks.
# Note: bash is included per spec but could execute arbitrary commands;
# check creation is restricted to admin/conversation so risk is accepted.
# heartbeat_check_create/manage enable autonomous sequential pipelines:
# a check can spawn follow-up checks and disable itself when done.
# A stored or requested list is read through _allowed_tools: an old tool name
# (recall_recent) counts as the tool it became.
ALLOWED_TOOLS = frozenset(
    {
        "web_search",
        "web_fetch",
        "recall_deep",
        "bash",
        "read_file",
        "heartbeat_check_create",
        "heartbeat_check_manage",
    }
)


def _allowed_tools(tools: list[str] | None) -> list[str]:
    """``tools`` under their current names (no data migration rewrites a stored list), kept to ALLOWED_TOOLS."""
    return [t for t in canonical_tool_names(tools or []) if t in ALLOWED_TOOLS]


MIN_INTERVAL_SECONDS = 300  # 5 minutes minimum

# Metadata key stamped fresh by every enable/disable (Phase 2.8 revert guard).
_STATE_TOKEN_KEY = "enabled_state_token"


def _meta(model: Any) -> dict:
    return model.metadata_ if isinstance(model.metadata_, dict) else {}


CALLBACK_RETRY_DELAY_SECONDS = 30

# F099 Phase 0b: what a check's final, self-disabling run found travels to its
# consumers: the on_complete callback, and the DAG node the check runs for.
FINAL_RUN_FINDINGS_KEY = "final_run_findings"
MAX_FINAL_RUN_FINDINGS = 20
_URGENCIES = ("high", "normal", "low")
# Any case and any whitespace, as F098 neutralises <result_message>.
_FINDINGS_DELIMITER = re.compile(r"<(\s*/?\s*check_findings)", re.IGNORECASE)


def findings_payload(findings: list[Finding]) -> list[dict[str, Any]]:
    """A run's findings as the JSON that is stored and rendered."""
    return [
        {"summary": f.summary, "urgency": f.urgency, "needs_action": bool(f.needs_action)}
        for f in findings[:MAX_FINAL_RUN_FINDINGS]
    ]


def render_findings(items: list[dict[str, Any]]) -> str:
    """One line per finding. A summary is text the check's model wrote, so its
    whitespace is collapsed (a newline would forge another finding line) and a
    delimiter inside it is neutralised; "" when there is nothing to show.
    At most MAX_FINAL_RUN_FINDINGS are rendered."""
    lines = []
    for item in items[:MAX_FINAL_RUN_FINDINGS]:  # stored JSON is not trusted to be capped
        if not isinstance(item, dict):
            continue
        summary = _FINDINGS_DELIMITER.sub(r"&lt;\1", " ".join(str(item.get("summary") or "").split()))
        if not summary:
            continue
        flag = " (needs action)" if item.get("needs_action") else ""
        # Stored JSON is not trusted: only a known urgency is rendered.
        urgency = item.get("urgency")
        if urgency not in _URGENCIES:
            urgency = "normal"
        lines.append(f"- [{urgency}] {summary}{flag}")
    return "\n".join(lines)


class DynamicCheck(BaseCheck):
    """A prompt-driven heartbeat check loaded from DB."""

    def __init__(
        self,
        check_id: str,
        name: str,
        prompt: str,
        tools: list[str],
        interval: int = 3600,
        timeout: int = 30,
        urgent: bool = False,
        runner: AgentRunner | None = None,
        model_override: str | Callable[[], str | None] | None = None,
        on_complete_prompt: str | None = None,
        on_complete_tools: list[str] | None = None,
        active_runs: dict[str, set[DynamicCheck]] | None = None,
        intention: dict | None = None,
        loader: DynamicCheckLoader | None = None,
        completion_node: str | None = None,
        guard: Any = check_guard.NO_GUARD,
        guards: check_guard.CheckGuardContext | None = None,
    ) -> None:
        super().__init__()
        self.check_id = check_id
        self.name = name
        self._prompt = prompt
        self._tools = _allowed_tools(tools)
        self.interval = interval
        self.timeout = timeout
        self.urgent_override = urgent
        self._runner = runner
        self._model_override = model_override
        self._cron_expr: str | None = None
        self.on_complete_prompt = on_complete_prompt
        self.on_complete_tools = _allowed_tools(on_complete_tools)
        self._self_disabled = False
        # F099 I3: the lineage of the DAG this check runs for (its row's
        # metadata.intention); read into the heartbeat_check context.
        self._intention = intention
        self._loader = loader
        self._completion_node = completion_node
        # F107 phase 3: the row's metadata.guard as written, or NO_GUARD with no such key (anything not an object,
        # null included, is refused as invalid, never ignored), and the loader's guard context.
        self._guard = guard
        self._guards = guards
        self._guard_in_flight = False
        # In-flight run tracking (codex P1, PR #656): disabling a check must
        # stop a run that is already executing, not only prevent the next one.
        # ``active_runs`` is owned by the loader so it can reach a running
        # instance even after the registry dropped or replaced it.
        self._active_runs = active_runs
        # One entry per in-flight run (a REST trigger can overlap a tick), and
        # the subset whose cancellation came from a disable.
        self._run_tasks: set[asyncio.Task] = set()
        self._disable_cancelled: set[asyncio.Task] = set()
        # The subset cancelled because a sibling run disabled the check.
        self._sibling_cancelled: set[asyncio.Task] = set()

    @property
    def intention_stamp(self) -> dict | None:
        """The lineage stamp of the DAG this check runs for (its row's ``metadata.intention``, F099 I3),
        or None for any check that is not a lineage's."""
        return self._intention

    def cancel_run(self, *, by_sibling_run: bool = False) -> bool:
        """Cancel this check's in-flight runs, if any. Returns True if any cancelled.

        A run never cancels itself: a check that disables itself from one of
        its own tool calls is finishing its final run, which must complete.
        ``by_sibling_run`` marks the cancelled runs as siblings of that final
        run, so they do not report the final run's outcome.
        """
        cancelled = False
        if self._guard_in_flight:
            # F107 phase 3: the guard is left to finish (it may be the check's action, and a kill would cut
            # it short); run() reads the flag once it returns and runs no turn.
            self._self_disabled = True
        for task in list(self._run_tasks):
            if _CURRENT_CHECK_RUN.get() is task:
                # The initiating run may live on an instance an ``update``
                # already replaced (codex P1, PR #656 round 9): record the
                # self-disable here, or its final_run reads False.
                self._self_disabled = True
                continue
            # A done turn whose run() has not resumed yet is still an active
            # run (codex P1, PR #656 round 7): mark it too, or it would return
            # self_disabled=True and fire on_complete for a disable it did
            # not make. run() removes a task from _run_tasks once consumed.
            self._disable_cancelled.add(task)
            if by_sibling_run:
                self._sibling_cancelled.add(task)
            if not task.done():
                task.cancel()
            cancelled = True
        if cancelled:
            self._self_disabled = True
        return cancelled

    def set_cron(self, cron_expr: str | None) -> None:
        """Set cron expression for scheduling."""
        self._cron_expr = cron_expr

    def is_due(self, now: datetime | None = None) -> bool:
        """Check if due, supporting cron expressions."""
        if not self.active:
            return False
        if self.consecutive_failures >= self.max_failures:
            return False
        now = now or datetime.now(UTC)
        if self._cron_expr:
            anchor = self.last_run or datetime(2000, 1, 1, tzinfo=UTC)
            cron = croniter(self._cron_expr, anchor)
            next_fire = cron.get_next(datetime)
            return now >= next_fire
        return super().is_due(now)

    async def run(self) -> CheckResult:
        """Execute the check by running the prompt through the agent."""
        if self._runner is None:
            return CheckResult()
        # Re-verify state at the actual execution boundary. _tick has a
        # synchronous pre-check, but a concurrent DAG task can disable this
        # check between that check and the first await inside this coroutine.
        # Rechecking here is race-free within the coroutine (no awaits yet).
        # Return skipped=True so callers can distinguish a no-op from a real
        # successful run and avoid recording spurious success stats.
        if not self.active or self._self_disabled:
            return CheckResult(skipped=True)

        session_id = f"dynamic-check-{self.name}-{uuid4().hex[:8]}"
        guarded = await self._run_guard(session_id)
        if guarded is None:
            return CheckResult(skipped=True)
        receipt, shadow = guarded
        if receipt is None:
            return CheckResult()  # the guard certified a no-op: no model call
        _, _, authority = lineage_from_stamp(self._intention)
        guard = tool_guard.current()
        pipeline_section = ""
        if self._completion_node and authority == AUTHORITY_INTERNAL and not self_completion_blocked():
            pipeline_section = (
                '\nWhen this step is finished, include "complete_check": true in the JSON response. '
                'Otherwise omit it. This ends only this check.'
            )
        elif authority != AUTHORITY_INTERNAL:
            available = {name for name in self._tools
                         if not guard or not guard.denies("heartbeat_check", session_id, name)}
            if "heartbeat_check_create" in available:
                pipeline_section += "\nYou can create follow-up checks with heartbeat_check_create."
            if "heartbeat_check_manage" in available:
                pipeline_section += (
                    "\nYou can manage checks with heartbeat_check_manage and disable yourself with "
                    f"heartbeat_check_manage(action='disable', name='{self.name}') when finished."
                )
        instruction = (
            f"[Dynamic Heartbeat Check: {self.name}]\n"
            f"You are running a heartbeat check. Your job is to evaluate "
            f"whether there is anything worth reporting.\n\n"
            f"Instructions: {self._prompt}\n"
            f"{pipeline_section}\n\n"
            f"Respond with a JSON object:\n"
            f'{{"has_findings": bool, "findings": [{{"summary": "...", '
            f'"urgency": "high|normal|low", "needs_action": bool}}]}}\n\n'
            f'If nothing noteworthy, return: {{"has_findings": false, "findings": []}}'
            f"{receipt}"
        )

        run_task = asyncio.create_task(
            self._run_turn(session_id, instruction),
            name=f"dynamic-check-run-{self.name}",
        )
        self._run_tasks.add(run_task)
        if self._active_runs is not None:
            self._active_runs.setdefault(self.name, set()).add(self)
        # For the shadow record (F107 phase 3): set once the turn is over. A run cancelled by our caller (a
        # shutdown, the runner's deadline) records nothing, like a subtask cut short by a shutdown.
        run_status: str | None = None
        findings: list[Finding] = []
        response_text: str | None = None
        try:
            try:
                response_text, _ctx, usage = await run_task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if run_task in self._disable_cancelled and not (current is not None and current.cancelling()):
                    # Cancelled by a disable, not by our caller: surface it as
                    # a failed run so the runner records it and never reads it
                    # as success (the runner's own cancel still propagates).
                    logger.info("DynamicCheck '%s' cancelled mid-run: check disabled", self.name)
                    run_status = "cancelled"
                    raise DynamicCheckCancelled(
                        f"check '{self.name}' was disabled while running",
                        by_sibling_run=run_task in self._sibling_cancelled,
                    ) from None
                raise
            except Exception:
                logger.exception("DynamicCheck '%s' failed", self.name)
                run_status = "failed"
                raise
            if run_task in self._disable_cancelled:
                # The turn swallowed the cancel and returned anyway: a run the
                # DAG terminated is still a failed run, never a completion.
                run_status = "cancelled"
                raise DynamicCheckCancelled(
                    f"check '{self.name}' was disabled while running",
                    by_sibling_run=run_task in self._sibling_cancelled,
                )

            findings = self._parse_findings(response_text or "")
            run_status = "completed"
            tokens = (usage or {}).get("input_tokens", 0) + (usage or {}).get("output_tokens", 0)
            return CheckResult(
                has_updates=bool(findings),
                findings=findings,
                tokens_used=tokens,
                self_disabled=self._self_disabled,
            )
        finally:
            # Decide here, while this run still owns run_task, whether it is
            # the check's self-disabling final run (codex P1, PR #656 round
            # 7). The caller must not re-read the live _self_disabled flag
            # later: a disable landing after this run ended (during the
            # awaits below or in the caller's stats write) is not this run's.
            outcome = RUN_OUTCOME.get()
            if outcome is not None:
                outcome["final_run"] = self._self_disabled and run_task not in self._sibling_cancelled
            if not run_task.done():
                run_task.cancel()
            self._run_tasks.discard(run_task)
            self._disable_cancelled.discard(run_task)
            self._sibling_cancelled.discard(run_task)
            self._leave_active_runs()
            if shadow is not None and run_status is not None:
                await self._record_acted(session_id, shadow, findings, run_status, response_text)
            try:
                await self._runner.end_conversation(session_id)
            except Exception:
                pass

    def _leave_active_runs(self) -> None:
        """Drop this instance from the loader's in-flight map once it has no run in flight."""
        if self._active_runs is not None and not self._run_tasks and not self._guard_in_flight:
            runs = self._active_runs.get(self.name)
            if runs is not None:
                runs.discard(self)
                if not runs:
                    self._active_runs.pop(self.name, None)

    def _base(self, session_id: str) -> dict[str, Any]:
        return {"check_id": self.check_id, "check_name": self.name, "run_id": session_id}

    async def _run_guard(
        self, session_id: str
    ) -> tuple[str | None, tuple[schedule_guard.GuardSpec, bool] | None] | None:
        """F107 phase 3: run the check's guard, if any, before its model turn (see ``check_guard``).

        Returns None when the run must not go on (a run of this check's guard is already in flight, or the check
        was disabled while its guard ran), ``(None, None)`` when the guard certified a no-op in skip mode, and
        otherwise ``(text, shadow)``: ``text`` is what the turn's instruction gets appended (the receipt, or "")
        and ``shadow`` the guard and its would-skip for the record of whether the model acted. Never raises,
        except for cancellation.
        """
        ctx = self._guards
        raw = self._guard
        if ctx is None or raw is check_guard.NO_GUARD or not ctx.enabled:
            return "", None
        base = self._base(session_id)
        from nous.dag.store import DAG_CHECK_NAME_PREFIX

        dag_owned = self._intention is not None or self.name.startswith(DAG_CHECK_NAME_PREFIX)
        resolved = check_guard.resolve(raw, ctx.commands, check_timeout=self.timeout, dag_owned=dag_owned)
        spec = resolved.spec
        if spec is None:
            name = raw.get("name") if isinstance(raw, dict) else None
            logger.warning(
                "Check '%s': its guard %r was not run (%s)", self.name, name, resolved.detail or resolved.reason
            )
            await check_guard.emit_safely(
                ctx,
                check_guard.UNRESOLVED,
                {**base, "guard": {"name": name[:100] if isinstance(name, str) else None,
                                   "reason": resolved.reason, "detail": resolved.detail}},
                session_id,
            )  # fmt: skip
            if not self.active or self._self_disabled:  # disabled while the record was written (#656)
                return None
            return check_guard.not_run_note(raw, resolved), None
        if self.name in ctx.running:
            logger.info("Check '%s': its guard is already running in another run; skipping this run", self.name)
            return None
        ctx.running.add(self.name)
        self._guard_in_flight = True
        if self._active_runs is not None:
            self._active_runs.setdefault(self.name, set()).add(self)  # so a disable meanwhile reaches this run
        try:
            result = await schedule_guard.run_guard(spec)
        except asyncio.CancelledError:
            # run_guard killed the command's process group; a run cut short has no result to record.
            logger.warning("Check '%s': its guard %r was cut short by a cancellation", self.name, spec.name)
            raise
        finally:
            ctx.running.discard(self.name)
            self._guard_in_flight = False
            self._leave_active_runs()
        would_skip = schedule_guard.should_skip(spec, result)
        skip = spec.mode == schedule_guard.MODE_SKIP and would_skip
        await check_guard.emit_safely(
            ctx, check_guard.RAN, {**base, "guard": schedule_guard.record(spec, result, skipped=skip)}, session_id
        )
        if skip:
            logger.info("Check '%s' skipped by its guard", self.name)
            return None, None
        logger.info(
            "Guard of check '%s' ran (mode=%s exit=%s timed_out=%s error=%s would_skip=%s); running the turn",
            self.name, spec.mode, result.exit_code, result.timed_out, result.error, would_skip,
        )  # fmt: skip
        if not self.active or self._self_disabled:
            logger.info("Check '%s' was disabled while its guard ran; no turn", self.name)
            return None
        shadow = (spec, would_skip) if spec.mode == schedule_guard.MODE_SHADOW else None
        return schedule_guard.receipt(spec, result), shadow

    async def _record_acted(
        self,
        session_id: str,
        shadow: tuple[schedule_guard.GuardSpec, bool],
        findings: list[Finding],
        run_status: str,
        response: str | None,
    ) -> None:
        """After the turn of a shadow-guarded run, persist whether the model acted (``schedule_guard.acted_signals``
        and ``acted_verdict``, phase 2's one definition) in a ``check_guard_acted`` event. Never raises."""
        ctx = self._guards
        if ctx is None:
            return
        spec, would_skip = shadow
        try:
            ledger = await ctx.ledger(session_id)
            signals = check_guard.acted(findings_payload(findings), ledger=ledger, command=spec.command)
            seen = run_status == "completed" and check_guard.observed(response)
        except Exception:
            logger.exception("Check '%s': could not tell whether the model acted", self.name)
            return
        await check_guard.emit_safely(
            ctx,
            check_guard.ACTED,
            {**self._base(session_id), "guard": {"name": spec.name, "mode": spec.mode, "would_skip": would_skip},
             "acted": schedule_guard.acted_verdict(signals, observed=seen), "acted_by": signals,
             "observed": seen, "run_status": run_status, "ledger_persisted": ctx.ledger_persisted},
            session_id,
        )  # fmt: skip

    async def _run_turn(self, session_id: str, instruction: str) -> tuple:
        """Run the agent turn inside this check's own run task."""
        assert self._runner is not None
        _CURRENT_CHECK_RUN.set(asyncio.current_task())
        intention_id, root_intention_id, authority = lineage_from_stamp(self._intention)
        result = await self._runner.run_turn(
            session_id,
            instruction,
            platform="heartbeat",
            skip_episode=True,
            is_subtask=True,
            tool_filter=self._tools if self._tools else None,
            model_override=self._model_override() if callable(self._model_override) else self._model_override,
            is_background=True,
            context=ExecutionContext(
                kind="heartbeat_check",
                session_id=session_id,
                declared_tools=tuple(self._tools) or None,
                check_name=self.name,
                intention_id=intention_id,
                root_intention_id=root_intention_id,
                authority=authority,
            ),
        )

        if (
            self._completion_node and authority == AUTHORITY_INTERNAL and self._loader is not None
            and not getattr(result[1], "refuse_active", False)
        ):
            try:
                data = json.loads(result[0])
            except (TypeError, ValueError):
                data = None
            if (
                isinstance(data, dict) and data.get("complete_check") is True
                and data.keys() <= {"complete_check", "has_findings", "findings"}
                and type(data.get("has_findings")) is bool
                and isinstance(data.get("findings"), list)
                and data["has_findings"] == bool(data["findings"])
                and all(isinstance(item, dict) and isinstance(item.get("summary"), str)
                        and item["summary"].strip() and item.keys() <= {"summary", "urgency", "needs_action"}
                        and item.get("urgency", "normal") in _URGENCIES
                        and type(item.get("needs_action", False)) is bool for item in data["findings"])
            ):
                self._parse_findings(result[0])  # validate before committing the disable
                async with self._loader._mutation_lock:
                    await self._loader._manage_check_locked("disable", self.name, None, completing=self)
        return result

    def _parse_findings(self, response: str) -> list[Finding]:
        """Extract findings from LLM JSON response."""
        from nous.handlers import parse_llm_json

        try:
            data = parse_llm_json(response)
        except (json.JSONDecodeError, ValueError):
            return []

        if not isinstance(data, dict) or not data.get("has_findings"):
            return []

        findings = []
        for item in data.get("findings", []):
            if not isinstance(item, dict):
                continue
            summary = item.get("summary", "").strip()
            if not summary:
                continue
            urgency = item.get("urgency", "normal")
            if urgency not in ("high", "normal", "low"):
                urgency = "normal"
            findings.append(
                Finding(
                    source=f"dynamic:{self.name}",
                    summary=summary[:200],
                    urgency=urgency,
                    needs_action=item.get("needs_action", False),
                    raw_data={"check_id": self.check_id, "dynamic": True},
                )
            )

        return findings

    def signature(self) -> str:
        """Return a signature string for change detection."""
        return (
            f"{self.check_id}|{self._completion_node}|{self._intention}|{self.name}|"
            f"{self._prompt}|{self._tools}|{self.interval}|{self.timeout}|"
            f"{self.urgent_override}|{self._cron_expr}|{self.on_complete_prompt}|{self.on_complete_tools}|"
            f"{json.dumps(self._guard, sort_keys=True, default=str)}"
        )


class DynamicCheckLoader:
    """Loads dynamic checks from DB and registers them in CheckRegistry."""

    def __init__(
        self,
        db: Database,
        registry: CheckRegistry,
        runner: AgentRunner | None = None,
        agent_id: str = "nous",
        max_checks: int = 10,
        model_override: str | Callable[[], str | None] | None = None,
        default_timeout: int = 30,
        guards: check_guard.CheckGuardContext | None = None,
    ) -> None:
        self._db = db
        self._guards = guards  # F107 phase 3: None means no check runs a guard
        self._registry = registry
        self._runner = runner
        self._agent_id = agent_id
        self._max_checks = max_checks
        self._model_override = model_override
        self._default_timeout = default_timeout
        self._loaded_ids: set[str] = set()
        self._id_to_name: dict[str, str] = {}
        self._signatures: dict[str, str] = {}  # name -> signature for change detection
        # name -> instances with a run in flight (maintained by DynamicCheck.run)
        self._active_runs: dict[str, set[DynamicCheck]] = {}
        # codex P1 (PR #656 round 8): sync() reconciles a DB snapshot against
        # _loaded_ids/_signatures, which create_check and manage_check mutate
        # from other tasks (the DAG loop, REST). Interleaved, a stale snapshot
        # unregisters a just-created check or resurrects a just-disabled one,
        # so sync, create and manage run one at a time.
        self._mutation_lock = asyncio.Lock()

    def _cancel_active_runs(self, name: str) -> None:
        """Cancel every in-flight run of ``name`` (a disabled check stops now)."""
        checks = list(self._active_runs.get(name, ()))
        # A run of ``name`` disabling its own check is that check's final run;
        # the runs cancelled here are its siblings, not the final run.
        initiator = _CURRENT_CHECK_RUN.get()
        by_sibling_run = initiator is not None and any(initiator in c._run_tasks for c in checks)
        for check in checks:
            if check.cancel_run(by_sibling_run=by_sibling_run):
                logger.info("F034.5: Cancelled in-flight run of disabled check '%s'", name)

    def _has_cancellable_run(self, name: str) -> bool:
        """Whether ``_cancel_active_runs(name)`` would cancel a run now: any
        in-flight run of ``name`` other than the one making this call (a
        check disabling itself finishes its own run; it is never cancelled).
        A run whose guard is running counts (F107 phase 3): the disable lets the
        guard finish but drops its turn, so it cancels that run all the same."""
        initiator = _CURRENT_CHECK_RUN.get()
        return any(
            check._guard_in_flight or any(task is not initiator for task in check._run_tasks)
            for check in self._active_runs.get(name, ())
        )

    def set_runner(self, runner: AgentRunner) -> None:
        """Set the runner after construction (needed when runner is created in start())."""
        self._runner = runner
        # Update all existing checks with the new runner
        for name in list(self._id_to_name.values()):
            check = self._registry.get_check(name)
            if check and isinstance(check, DynamicCheck):
                check._runner = runner

    async def sync(self) -> int:
        """Load/reload dynamic checks from DB. Returns count of active checks."""
        async with self._mutation_lock:
            return await self._sync_locked()

    async def _sync_locked(self) -> int:
        """sync() body; the caller holds ``_mutation_lock``."""
        rows = await self._fetch_enabled()

        current_ids = {str(r.id) for r in rows}

        # Unregister removed/disabled checks
        for check_id in self._loaded_ids - current_ids:
            name = self._id_to_name.get(check_id)
            if name:
                self._registry.unregister(name)
                self._signatures.pop(name, None)
                self._cancel_active_runs(name)
                logger.info("F034.5: Unregistered dynamic check '%s'", name)

        # Register new/updated checks
        registered = 0
        for row in rows:
            check_id = str(row.id)
            name = row.name

            # Reject names that collide with permanent checks
            existing = self._registry.get_check(name)
            if existing and name in self._registry._permanent:
                logger.warning(
                    "F034.5: Skipping dynamic check '%s' — collides with permanent check",
                    name,
                )
                continue

            check = DynamicCheck(
                check_id=check_id,
                name=name,
                prompt=row.prompt,
                tools=row.tools or [],
                interval=row.interval_seconds,
                timeout=row.timeout_seconds,
                urgent=row.urgent,
                runner=self._runner,
                model_override=self._model_override,
                on_complete_prompt=row.on_complete_prompt,
                on_complete_tools=row.on_complete_tools or [],
                active_runs=self._active_runs,
                intention=_meta(row).get("intention"),
                loader=self,
                completion_node=_meta(row).get("dag_node_id") if _meta(row).get("self_complete") is True else None,
                guard=_meta(row).get("guard", check_guard.NO_GUARD),
                guards=self._guards,
            )
            check.set_cron(row.cron_expr)

            # Skip re-registration if unchanged
            sig = check.signature()
            if name in self._signatures and self._signatures[name] == sig:
                registered += 1
                continue

            # Preserve runtime state from old check (P2-2 review fix)
            old_check = self._registry.get_check(name)
            if old_check and isinstance(old_check, DynamicCheck):
                check.last_run = old_check.last_run
                check.consecutive_failures = old_check.consecutive_failures

            self._registry.register(check, permanent=False)
            self._id_to_name[check_id] = name
            self._signatures[name] = sig
            registered += 1
            logger.info("F034.5: Registered dynamic check '%s' (interval=%ds)", name, check.interval)

        # Clean up id_to_name for removed checks
        removed_ids = self._loaded_ids - current_ids
        for check_id in removed_ids:
            self._id_to_name.pop(check_id, None)

        self._loaded_ids = current_ids
        return registered

    async def _fetch_enabled(self) -> list:
        """Fetch all enabled dynamic checks for this agent."""
        from nous.storage.models import DynamicCheckModel

        async with self._db.session() as session:
            result = await session.execute(
                select(DynamicCheckModel)
                .where(DynamicCheckModel.agent_id == self._agent_id)
                .where(DynamicCheckModel.enabled == True)  # noqa: E712
            )
            return list(result.scalars().all())

    async def update_run_stats(
        self,
        check_id: str,
        success: bool,
        error_msg: str | None = None,
    ) -> None:
        """Update run statistics in DB after a check execution."""
        from nous.storage.models import DynamicCheckModel

        async with self._db.session() as session:
            if success:
                await session.execute(
                    update(DynamicCheckModel)
                    .where(DynamicCheckModel.id == check_id)
                    .values(
                        run_count=DynamicCheckModel.run_count + 1,
                        last_run_at=datetime.now(UTC),
                        updated_at=datetime.now(UTC),
                    )
                )
            else:
                await session.execute(
                    update(DynamicCheckModel)
                    .where(DynamicCheckModel.id == check_id)
                    .values(
                        run_count=DynamicCheckModel.run_count + 1,
                        error_count=DynamicCheckModel.error_count + 1,
                        last_error=error_msg,
                        last_run_at=datetime.now(UTC),
                        updated_at=datetime.now(UTC),
                    )
                )
            await session.commit()

    async def record_final_findings(self, check_id: str, findings: list[dict[str, Any]]) -> None:
        """F099 Phase 0b: keep what the check's final, self-disabling run found.

        Merged into the row's metadata in SQL, so the DAG owner key and the
        enabled_state_token other paths wrote are kept. The DAG orchestrator
        reads it back through check_metadata() when it completes the node.
        Its own write, not part of update_run_stats (whose NO RETRY contract
        is about a relative increment).
        """
        from nous.storage.models import DynamicCheckModel

        # Python objects only, never a pre-serialised string: cast(<str>, JSONB)
        # would JSON-encode the string a second time, and `metadata || <jsonb
        # string>` yields an ARRAY (review M1). The cast is needed so the list
        # is bound as JSON, not as a Postgres ARRAY. Same pattern as
        # enable_if_unchanged's merge.
        merged = func.coalesce(DynamicCheckModel.metadata_, func.jsonb_build_object()).op("||")(
            func.jsonb_build_object(FINAL_RUN_FINDINGS_KEY, cast(findings, JSONB))
        )
        async with self._db.session() as session:
            await session.execute(
                update(DynamicCheckModel)
                .where(DynamicCheckModel.id == check_id)  # as update_run_stats: no UUID import needed
                .where(DynamicCheckModel.agent_id == self._agent_id)
                .values(metadata_=merged, updated_at=datetime.now(UTC))
            )
            await session.commit()

    async def get_successful_run_count(self, name: str) -> int | None:
        """Return a dynamic check's SUCCESSFUL run count, or None if no row exists.

        codex P1 (quiet-hours check-node fix, round 3): the DAG
        orchestrator needs evidence a check's heartbeat worker has
        actually COMPLETED a run before trusting a shell
        completion_check's "success" — raw run_count is not that
        signal, because update_run_stats() increments it on every
        execution attempt, success OR failure (error_count is bumped
        alongside it only on the failure branch — confirmed the sole
        writer of both columns anywhere in the codebase). A check
        whose first LLM turn errors would satisfy a bare run_count>0
        test despite never doing real work.

        run_count - error_count is exactly the count of successful
        completions, computed here rather than in the caller so a
        stale intermediate read can't desync the two.
        """
        from nous.storage.models import DynamicCheckModel

        async with self._db.session() as session:
            result = await session.execute(
                select(DynamicCheckModel.run_count - DynamicCheckModel.error_count)
                .where(DynamicCheckModel.agent_id == self._agent_id)
                .where(DynamicCheckModel.name == name)
            )
            return result.scalar_one_or_none()

    async def check_metadata(self, name: str) -> dict:
        """Return the metadata of this agent's check of that name, empty when
        there is no such check."""
        from nous.storage.models import DynamicCheckModel

        async with self._db.session() as session:
            result = await session.execute(
                select(DynamicCheckModel.metadata_)
                .where(DynamicCheckModel.agent_id == self._agent_id)
                .where(DynamicCheckModel.name == name)
            )
            metadata = result.scalars().first()
        return metadata if isinstance(metadata, dict) else {}

    async def is_check_disabled(self, name: str) -> bool | None:
        """Return whether a dynamic check's row exists and is disabled
        (enabled=False), or None if no row exists at all.

        codex P2 round 4 (quiet-hours check-node fix): a SECOND,
        independent evidence source for _heartbeat_worker_has_run when
        the successful-run counter reads zero. manage_check(action=
        "disable") commits model.enabled = False BEFORE unregistering
        the check — a durable DB fact that survives independently of
        whether the immediately-following update_run_stats(success=
        True) write in HeartbeatRunner._tick/.trigger_check succeeds.
        A worker that completed, self-disabled, and then hit a
        transient stats-write failure (that write is wrapped in a
        bare try/except that logs and swallows) would otherwise be
        indistinguishable from one that never ran — and with no
        worker left registered to ever retry the stats write, the
        node would wedge until wall-clock timeout: the ORIGINAL bug
        this whole fix wave exists to close, arriving behind a rarer
        trigger.

        This is NOT the registry-absence signal Finding C removed.
        That was an in-memory proxy any cold restart or failed
        DynamicCheckLoader.sync() satisfies trivially — indistinguishable
        from a genuine disable with no way to tell them apart.
        enabled=False is a committed row that only manage_check(
        action="disable") writes anywhere in this codebase (confirmed:
        enable/disable are the sole writers of this column; delete
        removes the row instead of flipping it; no migration or sweep
        touches it) — narrower and durable in a way the in-memory
        signal never was.

        Returns None, not False, when the row is entirely absent
        (deleted) — that is NOT evidence of anything and must not be
        conflated with a deliberate disable.
        """
        from nous.storage.models import DynamicCheckModel

        async with self._db.session() as session:
            result = await session.execute(
                select(DynamicCheckModel.enabled)
                .where(DynamicCheckModel.agent_id == self._agent_id)
                .where(DynamicCheckModel.name == name)
            )
            enabled = result.scalar_one_or_none()
            if enabled is None:
                return None
            return not enabled

    async def create_check(
        self,
        name: str,
        description: str,
        prompt: str,
        tools: list[str] | None = None,
        interval_seconds: int = 3600,
        cron_expr: str | None = None,
        timeout_seconds: int | None = None,
        urgent: bool = False,
        on_complete_prompt: str | None = None,
        on_complete_tools: list[str] | None = None,
        metadata: dict | None = None,
    ) -> dict[str, Any]:
        """Create a new dynamic check. Returns the check dict. ``metadata``,
        when given, is stored on the row: a DAG check records its node there."""
        async with self._mutation_lock:
            return await self._create_check_locked(
                name,
                description,
                prompt,
                tools,
                interval_seconds,
                cron_expr,
                timeout_seconds,
                urgent,
                on_complete_prompt,
                on_complete_tools,
                metadata,
            )

    async def _create_check_locked(
        self,
        name: str,
        description: str,
        prompt: str,
        tools: list[str] | None = None,
        interval_seconds: int = 3600,
        cron_expr: str | None = None,
        timeout_seconds: int | None = None,
        urgent: bool = False,
        on_complete_prompt: str | None = None,
        on_complete_tools: list[str] | None = None,
        metadata: dict | None = None,
    ) -> dict[str, Any]:
        """create_check() body; the caller holds ``_mutation_lock``."""
        if timeout_seconds is None:
            timeout_seconds = self._default_timeout
        from nous.storage.models import DynamicCheckModel

        # Validate required fields
        if not name or not name.strip():
            raise ValueError("Check name is required")
        if not prompt or not prompt.strip():
            raise ValueError("Check prompt is required")

        # Validate interval
        if interval_seconds < MIN_INTERVAL_SECONDS and not cron_expr:
            raise ValueError(f"Minimum interval is {MIN_INTERVAL_SECONDS} seconds")

        # Check max count
        current_count = len(self._loaded_ids)
        if current_count >= self._max_checks:
            raise DynamicCheckLimitReached(f"Maximum of {self._max_checks} dynamic checks reached")

        # Validate cron expression
        if cron_expr:
            try:
                croniter(cron_expr)
            except (ValueError, KeyError) as e:
                raise ValueError(f"Invalid cron expression: {e}")

        # Filter tools to allowed set
        validated_tools = _allowed_tools(tools)

        # Validate on_complete_tools
        validated_on_complete_tools = _allowed_tools(on_complete_tools)
        if validated_on_complete_tools and not set(validated_on_complete_tools).issubset(set(validated_tools)):
            raise ValueError("on_complete_tools must be a subset of check tools")

        # Reject permanent name collisions
        existing = self._registry.get_check(name)
        if existing and name in self._registry._permanent:
            raise ValueError(f"Name '{name}' conflicts with a permanent check")

        async with self._db.session() as session:
            model = DynamicCheckModel(
                agent_id=self._agent_id,
                name=name,
                description=description,
                prompt=prompt,
                tools=validated_tools,
                cron_expr=cron_expr,
                interval_seconds=interval_seconds,
                timeout_seconds=timeout_seconds,
                urgent=urgent,
                on_complete_prompt=on_complete_prompt,
                on_complete_tools=validated_on_complete_tools,
            )
            if metadata:
                model.metadata_ = dict(metadata)
            session.add(model)
            await session.commit()
            await session.refresh(model)

            check_id = str(model.id)
        # Undo journal: before a create there was no row.
        await undo_journal.record_safe(undo_journal.KIND_CHECK, "create", check_id, None, label=name)

        # Immediately register in registry (don't wait for next sync)
        check = DynamicCheck(
            check_id=check_id,
            name=name,
            prompt=prompt,
            tools=validated_tools,
            interval=interval_seconds,
            timeout=timeout_seconds,
            urgent=urgent,
            runner=self._runner,
            model_override=self._model_override,
            on_complete_prompt=on_complete_prompt,
            on_complete_tools=validated_on_complete_tools,
            active_runs=self._active_runs,
            intention=(metadata or {}).get("intention"),
            loader=self,
            completion_node=metadata.get("dag_node_id") if metadata and metadata.get("self_complete") is True else None,
            guard=(metadata or {}).get("guard", check_guard.NO_GUARD),
            guards=self._guards,
        )
        check.set_cron(cron_expr)
        self._registry.register(check, permanent=False)
        self._loaded_ids.add(check_id)
        self._id_to_name[check_id] = name
        self._signatures[name] = check.signature()

        return {
            "id": check_id,
            "name": name,
            "description": description,
            "interval_seconds": interval_seconds,
            "cron_expr": cron_expr,
            "tools": validated_tools,
            "urgent": urgent,
            "on_complete_prompt": on_complete_prompt,
            "on_complete_tools": validated_on_complete_tools,
        }

    async def manage_check(
        self,
        action: str,
        name: str | None = None,
        updates: dict | None = None,
        *,
        capture: dict | None = None,
    ) -> dict[str, Any]:
        """List, enable, disable, delete, or update a dynamic check.

        Every enable/disable stamps a fresh ``enabled_state_token`` in the
        row's metadata. ``capture``, when given to a disable, receives the
        check's prior ``enabled`` and the token this disable wrote, so a
        compensation revert can refuse once anyone has toggled it since
        (``enable_if_unchanged``). A ``capture["persist"]`` coroutine is
        awaited with the disable's session before its commit.
        """
        async with self._mutation_lock:
            return await self._manage_check_locked(
                action,
                name,
                updates,
                capture=capture,
            )

    async def _manage_check_locked(
        self,
        action: str,
        name: str | None,
        updates: dict | None,
        *,
        capture: dict | None = None,
        completing: DynamicCheck | None = None,
    ) -> dict[str, Any]:
        """manage_check() body; the caller holds ``_mutation_lock``."""
        from nous.storage.models import DynamicCheckModel

        if action == "list":
            return await self._list_checks()

        if not name:
            raise ValueError("Name required for action: " + action)

        async with self._db.session() as session:
            # Row-locked: every action below is a read-modify-write of this
            # row, and a concurrent revert (enable_if_unchanged, outside
            # _mutation_lock) must not commit between this read and the
            # commit. Unlocked, a disable of an already-disabled row flushes
            # no `enabled` at all and leaves the revert's enable in place.
            # For a recorded disable the lock also makes the prior state
            # recorded in this transaction exact.
            stmt = (
                select(DynamicCheckModel)
                .where(DynamicCheckModel.agent_id == self._agent_id)
                .where(DynamicCheckModel.name == name)
                .with_for_update()
            )
            result = await session.execute(stmt)
            model = result.scalar_one_or_none()
            if model is None:
                raise ValueError(f"Dynamic check '{name}' not found")

            if completing is not None:
                from nous.storage.models import DAGNode, ExecutionDAG

                live = await session.scalar(
                    select(DAGNode.id).join(ExecutionDAG).where(
                        ExecutionDAG.agent_id == self._agent_id, ExecutionDAG.status.in_(("pending", "running")),
                        DAGNode.id == UUID(completing._completion_node), DAGNode.node_type == "check",
                        DAGNode.check_name == name, DAGNode.status == "running",
                        func.trim(func.coalesce(DAGNode.completion_check, "")) == "",
                    )
                )
                task = asyncio.current_task()
                if (
                    live is None or self_completion_blocked()
                    or task not in completing._run_tasks or task is not _CURRENT_CHECK_RUN.get()
                    or task.cancelling() or task in completing._disable_cancelled
                    or not model.enabled or completing._self_disabled or not completing.active
                    or self._registry.is_fenced(name) or self._registry.get_check(name) is not completing
                    or str(model.id) != completing.check_id or _meta(model).get("self_complete") is not True
                    or _meta(model).get("dag_node_id") != completing._completion_node
                    or _meta(model).get("intention") != completing.intention_stamp
                ):
                    raise DynamicCheckCancelled("Check is no longer the active workflow step")

            # Undo journal: each action records the row before it (never
            # blocks), inside a block that discards the snapshot when the
            # action does not commit. disable and update record only once
            # they will proceed.
            if action == "enable":
                async with undo_journal.discard_on_failure() as snapshot:
                    await snapshot.record_model(undo_journal.KIND_CHECK, action, model, label=name)
                    model.enabled = True
                    model.metadata_ = {**_meta(model), _STATE_TOKEN_KEY: uuid4().hex}
                    model.updated_at = datetime.now(UTC)
                    await session.commit()
                await self._sync_locked()
                return {"status": "enabled", "name": name}

            elif action == "disable":
                # codex P1 (PR #652 r11): a disable that cancels an in-flight
                # run cannot be undone -- re-enabling restores the schedule,
                # not the interrupted run. Decided from the registry
                # _cancel_active_runs reads, before anything is written.
                cancels_run = capture is not None and self._has_cancellable_run(name)
                if cancels_run and capture.get("refuse_if_running"):
                    raise ValueError(
                        f"check '{name}' has an active run; disabling it now would cancel that run, "
                        "which is not undoable. Nothing was changed; retry once the run has finished"
                    )
                # From the check above until the commit lands, no run of this
                # check may start (run() re-checks _self_disabled before it
                # registers in _active_runs, with no await between), so the
                # answer cannot go stale. Undone if the disable does not land.
                # Not for a disable that cancels anyway: a run finishing
                # mid-commit would then report a self-disable it did not make.
                gate = self._registry.get_check(name) if capture is not None and not cancels_run else None
                if not (isinstance(gate, DynamicCheck) and not gate._self_disabled):
                    gate = None
                if gate is not None:
                    gate._self_disabled = True
                # Chosen before the write (codex P2, PR #717): a cancel
                # during the write must still know which snapshot to discard.
                snapshot_id: str | None = uuid4().hex
                try:
                    # Undo journal (never blocks), recorded only once the
                    # disable will proceed: the refusal above is decided and
                    # gated before this await (codex P2, PR #715), so a run
                    # starting mid-write cannot turn it into a refusal that
                    # leaves the snapshot behind.
                    if (
                        await undo_journal.record_model_safe(
                            undo_journal.KIND_CHECK, action, model, label=name, snapshot_id=snapshot_id
                        )
                        is None
                    ):
                        # Nothing landed: a discard would only leave a
                        # tombstone no write ever consumes (#718).
                        snapshot_id = None
                    prior_enabled = model.enabled
                    token = uuid4().hex
                    model.enabled = False
                    model.metadata_ = {**_meta(model), _STATE_TOKEN_KEY: token}
                    model.updated_at = datetime.now(UTC)
                    # Filled BEFORE the commit: a call cancelled while the
                    # commit is in flight still reports the token it may have
                    # written. The revert matches on that token, so a disable
                    # that never committed can never be "reverted".
                    if capture is not None:
                        capture["prior_enabled"] = prior_enabled
                        capture["written"] = {"check_id": str(model.id), _STATE_TOKEN_KEY: token}
                        # The compensation snapshot is written in THIS
                        # transaction: the disable and its revert record
                        # commit (or roll back) together. A disable that
                        # cancels a run records no written state, so it is
                        # never revertible.
                        persist = capture.get("persist")
                        if persist is not None and not cancels_run:
                            await persist(session, capture)
                    await session.commit()
                except BaseException:
                    if gate is not None:
                        gate._self_disabled = False
                    # A disable that did not land must leave no snapshot an
                    # undo could apply over newer settings. A cancel during
                    # the commit itself may drop a landed disable's snapshot:
                    # that loses its undo, never applies a wrong one.
                    await undo_journal.discard_safe(snapshot_id)
                    raise
                # codex P2 (PR #656): flag the in-memory check only once the
                # disable is durable. Flagging before the commit left a failed
                # commit with an enabled, registered check whose run() skips
                # forever (sync() keeps the instance: same signature).
                existing = self._registry.get_check(name)
                if existing and isinstance(existing, DynamicCheck):
                    existing._self_disabled = True
                self._registry.unregister(name)
                self._signatures.pop(name, None)
                # codex P1 (PR #656): a DAG reap/cancel lands here while the
                # check may already be mid-run; stop that run instead of
                # letting it keep calling tools until its own timeout.
                self._cancel_active_runs(name)
                check_id = str(model.id)
                self._loaded_ids.discard(check_id)
                self._id_to_name.pop(check_id, None)
                return {"status": "disabled", "name": name}

            elif action == "delete":
                check_id = str(model.id)
                async with undo_journal.discard_on_failure() as snapshot:
                    await snapshot.record_model(undo_journal.KIND_CHECK, action, model, label=name)
                    await session.delete(model)
                    await session.commit()
                self._registry.unregister(name)
                self._signatures.pop(name, None)
                self._cancel_active_runs(name)
                self._loaded_ids.discard(check_id)
                self._id_to_name.pop(check_id, None)
                return {"status": "deleted", "name": name}

            elif action == "update":
                if not updates:
                    raise ValueError("No updates provided")
                allowed_fields = {
                    "description",
                    "prompt",
                    "tools",
                    "interval_seconds",
                    "cron_expr",
                    "timeout_seconds",
                    "urgent",
                    "on_complete_prompt",
                    "on_complete_tools",
                }
                # Validated in full before anything is set or recorded: a
                # rejected update must not leave an undo-journal snapshot.
                changes: dict[str, Any] = {}
                for key, value in updates.items():
                    if key not in allowed_fields:
                        continue
                    # Type validation
                    if key in ("interval_seconds", "timeout_seconds") and not isinstance(value, int):
                        raise ValueError(f"{key} must be an integer")
                    if key == "tools" and not isinstance(value, list):
                        raise ValueError("tools must be a list")
                    if key == "urgent" and not isinstance(value, bool):
                        raise ValueError("urgent must be a boolean")
                    if key == "on_complete_tools" and not isinstance(value, list):
                        raise ValueError("on_complete_tools must be a list")
                    if key == "tools":
                        value = _allowed_tools(value)
                    if key == "on_complete_tools":
                        value = _allowed_tools(value)
                    if key == "interval_seconds" and value < MIN_INTERVAL_SECONDS:
                        raise ValueError(f"Minimum interval is {MIN_INTERVAL_SECONDS} seconds")
                    changes[key] = value
                if not changes:
                    # No allowed field: nothing to record, write or resync.
                    return {"status": "updated", "name": name}

                def _after(key: str) -> Any:
                    return changes[key] if key in changes else getattr(model, key)

                # If cron_expr was removed, validate interval is still >= minimum
                if updates.get("cron_expr") is None and _after("cron_expr") is None:
                    if _after("interval_seconds") < MIN_INTERVAL_SECONDS:
                        raise ValueError(
                            f"Minimum interval is {MIN_INTERVAL_SECONDS} seconds "
                            f"(current: {_after('interval_seconds')}s) — set a valid interval or cron expression"
                        )
                # Re-validate on_complete_tools subset after all updates (a stored list may hold an old name)
                current_tools = set(_allowed_tools(_after("tools")))
                current_on_complete = set(_allowed_tools(_after("on_complete_tools")))
                if current_on_complete and not current_on_complete.issubset(current_tools):
                    raise ValueError("on_complete_tools must be a subset of check tools")
                # Undo journal: the row before this update (never blocks).
                async with undo_journal.discard_on_failure() as snapshot:
                    await snapshot.record_model(undo_journal.KIND_CHECK, action, model, label=name)
                    for key, value in changes.items():
                        setattr(model, key, value)
                    model.updated_at = datetime.now(UTC)
                    await session.commit()
                await self._sync_locked()
                return {"status": "updated", "name": name}

            else:
                raise ValueError(f"Unknown action: {action}")

    async def restore_row(
        self,
        check_id: UUID,
        before: dict[str, Any] | None,
        *,
        on_current: Callable[[Mapping[str, Any] | None], Awaitable[None]],
    ) -> tuple[bool, str]:
        """Undo journal: put check ``check_id`` back to ``before`` (its column
        values) and resync the registry, under ``_mutation_lock``. When
        ``before`` is None (the snapshot was taken at its create) the check is
        disabled, never deleted. ``on_current`` gets the row as it is now
        before anything changes; if it raises, nothing changes. A DAG node's
        check is refused: the DAG loop reads its enabled state as the node's
        progress, which a restore must not move."""
        from nous.dag.store import DAG_CHECK_NAME_PREFIX, dag_check_nodes
        from nous.storage.models import DAGNode, DynamicCheckModel

        table = DynamicCheckModel.__table__
        async with self._mutation_lock:
            async with self._db.session() as session:
                current = (
                    await session.execute(
                        select(table)
                        .where(table.c.id == check_id)
                        .where(table.c.agent_id == self._agent_id)
                        .with_for_update()
                    )
                ).mappings().first()
                names = {row["name"] for row in (current, before) if row is not None}
                for name in names:
                    dag_owned = name.startswith(DAG_CHECK_NAME_PREFIX) or (
                        await session.execute(
                            dag_check_nodes(self._agent_id).where(DAGNode.check_name == name).limit(1)
                        )
                    ).first() is not None
                    if dag_owned:
                        return False, f"check {name!r} belongs to a DAG node; restore refused, nothing changed"
                if before is None and (current is None or not current["enabled"]):
                    return True, f"check {check_id} is already absent or disabled"
                if before is not None:
                    if before.get("agent_id") != self._agent_id or before.get("id") != check_id:
                        return False, "snapshot belongs to another check or agent; nothing changed"
                    clash = (
                        await session.execute(
                            select(table.c.id)
                            .where(table.c.agent_id == self._agent_id)
                            .where(table.c.name == before["name"])
                            .where(table.c.id != check_id)
                        )
                    ).first()
                    if clash is not None:
                        return False, f"another check is now named {before['name']!r}; nothing changed"
                await on_current(dict(current) if current is not None else None)
                if before is None:
                    name = current["name"]
                else:
                    values = dict(before)
                    # The journal lives in the workspace: a row read from it
                    # gets the same tool filter as create_check.
                    for key in ("tools", "on_complete_tools"):
                        values[key] = _allowed_tools(values.get(key))
                    if current is None:
                        await session.execute(insert(table).values(**values))
                    else:
                        values.pop("id")
                        # Runs may have completed after the snapshot: their
                        # history (status, self-tuning) is never rewound.
                        for column in ("run_count", "error_count", "last_run_at", "last_error"):
                            values[column] = current[column]
                        await session.execute(update(table).where(table.c.id == check_id).values(**values))
                    await session.commit()
            if before is None:
                await self._manage_check_locked("disable", name, None)
                return True, f"disabled check {name!r} (undoing its create; rows are never deleted)"
            await self._sync_locked()
            return True, f"restored check {before['name']!r}"

    async def is_enabled(self, name: str, check_id: str) -> bool:
        """Whether check ``name`` is still the row ``check_id`` and enabled."""
        from uuid import UUID

        from nous.storage.models import DynamicCheckModel

        async with self._db.session() as session:
            result = await session.execute(
                select(DynamicCheckModel.enabled)
                .where(DynamicCheckModel.agent_id == self._agent_id)
                .where(DynamicCheckModel.name == name)
                .where(DynamicCheckModel.id == UUID(check_id))
            )
            return result.scalar_one_or_none() is True

    async def enable_if_unchanged(self, name: str, check_id: str, token: str) -> bool:
        """Re-enable check ``name`` only while it is still the disabled row
        ``check_id`` carrying ``token`` -- the state one disable left. Any
        later enable/disable (or delete and re-create) changes that, and the
        conditional update then touches nothing. Returns whether it enabled."""
        from uuid import UUID

        from nous.storage.models import DynamicCheckModel

        async with self._db.session() as session:
            result = await session.execute(
                update(DynamicCheckModel)
                .where(DynamicCheckModel.agent_id == self._agent_id)
                .where(DynamicCheckModel.name == name)
                .where(DynamicCheckModel.id == UUID(check_id))
                .where(DynamicCheckModel.enabled == False)  # noqa: E712
                .where(DynamicCheckModel.metadata_[_STATE_TOKEN_KEY].astext == token)
                .values(
                    enabled=True,
                    metadata_=DynamicCheckModel.metadata_.op("||")(
                        func.jsonb_build_object(_STATE_TOKEN_KEY, uuid4().hex)
                    ),
                    updated_at=datetime.now(UTC),
                )
            )
            await session.commit()
        if (result.rowcount or 0) != 1:
            return False
        # codex P2 on #652: the revert succeeded once the conditional update
        # commits. If sync() fails, the check is re-enabled in the DB but not
        # in the registry -- a transient state that the next periodic sync or
        # heartbeat tick will reconcile. Treat this as success (the revert
        # happened) rather than failure (which would leave the old token
        # invalid with no way to retry).
        try:
            await self.sync()
        except Exception:
            logger.warning(
                "F034.5: enable_if_unchanged succeeded but sync() failed for '%s'; "
                "check is re-enabled in DB and will appear on next tick",
                name,
                exc_info=True,
            )
        return True

    async def _list_checks(self) -> dict[str, Any]:
        """List all dynamic checks with status."""
        from nous.storage.models import DynamicCheckModel

        async with self._db.session() as session:
            result = await session.execute(
                select(DynamicCheckModel)
                .where(DynamicCheckModel.agent_id == self._agent_id)
                .order_by(DynamicCheckModel.created_at)
            )
            rows = list(result.scalars().all())

        checks = []
        for row in rows:
            registry_check = self._registry.get_check(row.name)
            checks.append(
                {
                    "name": row.name,
                    "description": row.description,
                    "enabled": row.enabled,
                    "interval_seconds": row.interval_seconds,
                    "cron_expr": row.cron_expr,
                    "urgent": row.urgent,
                    "tools": row.tools or [],
                    "run_count": row.run_count,
                    "error_count": row.error_count,
                    "last_error": row.last_error,
                    "last_run_at": row.last_run_at.isoformat() if row.last_run_at else None,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                    "created_by": row.created_by,
                    "on_complete_prompt": (row.on_complete_prompt or "")[:200] if row.on_complete_prompt else None,
                    "on_complete_tools": row.on_complete_tools or [],
                    "circuit_breaker_open": (
                        registry_check.consecutive_failures >= registry_check.max_failures if registry_check else False
                    ),
                }
            )

        return {"checks": checks, "count": len(checks), "max": self._max_checks}
