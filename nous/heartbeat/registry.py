"""Check registry and base check ABC (F034).

Manages registered checks, tracks schedules, and provides
circuit-breaker logic for failing checks.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from datetime import UTC, datetime

from nous.heartbeat.schemas import CheckResult, TunableParam

logger = logging.getLogger(__name__)

# The intervals a permanent check copies when it is built, by setting: PUT /heartbeat/config and the settings store push
# a change to the running check (``push_interval``).
CHECK_INTERVALS: dict[str, str] = {
    "heartbeat_health_interval": "health",
    "heartbeat_self_initiated_interval": "self_initiated",
}


class BaseCheck(ABC):
    """Abstract base for heartbeat checks."""

    name: str = "unnamed"
    interval: int = 3600  # seconds between runs
    timeout: int = 30  # max seconds per run
    active: bool = True
    urgent_override: bool = False  # if True, runs even during quiet hours
    # False makes every finding of the check owner-only, for the dashboard: the runner stamps it on the findings;
    # the urgent send, the accumulation alert and the daily digest (Telegram) skip them, and the a2ui
    # heartbeat_findings source and push_surface do not hand them to the model. They still reach the finding store,
    # GET /heartbeat/findings and the dashboard.
    chat_delivery: bool = True

    def __init__(self) -> None:
        self.last_run: datetime | None = None
        self.consecutive_failures: int = 0
        self.max_failures: int = 3
        # Audit HB-8 (2026-06-09): timestamp the breaker opening so it can
        # auto-recover via a half-open trial instead of staying open until a
        # manual REST reset (a transient outage would otherwise kill the check
        # permanently — e.g. a 9-min IMAP blip disabling the 180s email check).
        self._breaker_opened_at: datetime | None = None
        self._params: dict[str, TunableParam] = {}  # F034.3: tunable params

    @property
    def breaker_cooldown_seconds(self) -> float:
        """How long the breaker stays open before a half-open trial run.

        Proportional to the check interval (min 5 min) so fast checks recover
        quickly and slow checks don't thrash.
        """
        return max(self.interval * 3, 300)

    def is_due(self, now: datetime | None = None) -> bool:
        """Check if this check is due to run."""
        if not self.active:
            return False
        now = now or datetime.now(UTC)
        if self.consecutive_failures >= self.max_failures:
            # Circuit breaker open — HB-8: allow a single half-open trial once
            # the cooldown has elapsed. mark_success() closes it; mark_failure()
            # re-arms the cooldown for another attempt later.
            #
            # Review follow-up: derive the open time lazily from last_run when
            # _breaker_opened_at is unset. _breaker_opened_at is in-memory only,
            # so a DynamicCheckLoader re-sync (which copies consecutive_failures
            # + last_run onto a fresh object but not _breaker_opened_at) would
            # otherwise leave the breaker open with no timestamp -> permanently
            # not-due, re-introducing the exact bug HB-8 fixed for dynamic
            # checks. Falling back to last_run also covers any future
            # restore-from-persistence path.
            opened_at = self._breaker_opened_at or self.last_run
            if opened_at is None:
                return False
            open_for = (now - opened_at).total_seconds()
            return open_for >= self.breaker_cooldown_seconds
        if self.last_run is None:
            return True
        elapsed = (now - self.last_run).total_seconds()
        return elapsed >= self.interval

    def mark_success(self) -> None:
        """Record a successful run."""
        self.last_run = datetime.now(UTC)
        self.consecutive_failures = 0
        self._breaker_opened_at = None

    def mark_failure(self) -> None:
        """Record a failed run."""
        self.last_run = datetime.now(UTC)
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.max_failures:
            # (Re)arm the cooldown each time we fail while open so a failed
            # half-open trial waits another cooldown before the next attempt.
            self._breaker_opened_at = self.last_run
            logger.warning(
                "Check '%s' circuit breaker opened after %d consecutive failures "
                "(half-open retry in %.0fs)",
                self.name, self.consecutive_failures, self.breaker_cooldown_seconds,
            )

    def reset_circuit_breaker(self) -> None:
        """Manually reset the circuit breaker."""
        self.consecutive_failures = 0
        self._breaker_opened_at = None

    def tunable_params(self) -> dict[str, TunableParam]:
        """Return tunable parameters. Override in subclasses to define params."""
        return self._params

    def get_param(self, name: str) -> TunableParam | None:
        """Get a tunable parameter (returns full TunableParam, not just value)."""
        return self._params.get(name)

    def get_param_value(self, name: str) -> float:
        """Get parameter value as float. Returns 0 if not found."""
        p = self._params.get(name)
        return p.value if p else 0

    def set_param(self, name: str, value: float) -> bool:
        """Set a tunable parameter value (within bounds). Returns False if pinned or not found."""
        if name not in self._params:
            return False
        p = self._params[name]
        if p.pinned:
            return False
        clamped = max(p.min_val, min(p.max_val, value))
        self._params[name] = TunableParam(
            name=p.name, value=clamped,
            min_val=p.min_val, max_val=p.max_val,
            step=p.step, pinned=p.pinned,
            # Must thread through — set_param reconstructs the dataclass,
            # and dropping the flag would silently reset tuner direction.
            increases_findings=p.increases_findings,
        )
        return True

    @abstractmethod
    async def run(self) -> CheckResult:
        """Execute the check and return results."""
        ...


# Backstop bound on retained self-disabled run failures. Each is consumed when
# its DAG node is marked failed; this only caps failures whose node never syncs.
_MAX_RETAINED_DISABLED_RUN_FAILURES = 1024


def push_interval(registry: CheckRegistry, field: str, value: int) -> None:
    """Set the interval of the running check that copied the setting ``field`` (``CHECK_INTERVALS``), if it runs."""
    check = registry.get_check(CHECK_INTERVALS[field])
    if check is not None:
        check.interval = value


class CheckRegistry:
    """Registry of heartbeat checks with permanent/removable distinction."""

    def __init__(self) -> None:
        self._checks: dict[str, BaseCheck] = {}
        self._permanent: set[str] = set()
        # Execution state, kept apart from registration: a dynamic check can
        # unregister itself (manage_check disable) while its run is still
        # executing tools. The DAG orchestrator must key node completion on
        # the RUN finishing, not on registry absence, so the runner brackets
        # every run with begin_run/end_run.
        self._in_flight: dict[str, int] = {}
        # Checks whose self-disabling final run failed, awaiting the DAG
        # orchestrator to consume the failure (consume_self_disabled_run_failure).
        # Only failures are kept — a successful final run is read as
        # completion from registry absence alone — and insertion order bounds
        # the set, so a failure nobody consumes (its DAG was cancelled first)
        # cannot grow it without limit.
        self._disabled_run_failures: dict[str, None] = {}
        # Checks with pending DAG nodes that may consume their failure entry.
        # Entries in this set are protected from the cap-based eviction so a
        # slow-finishing DAG check's failure isn't dropped before consumption.
        self._dag_protected: set[str] = set()
        # Checks that may not start a new run: the DAG orchestrator fences a
        # check before persisting its node's terminal status, so no run can
        # start between that decision and the check's disable.
        self._fenced: set[str] = set()
        # Checks whose terminal node write is in progress: a disable followed
        # by enable during finalization must not drop the fence. Tracked
        # separately from _fenced so unfence() can still be the normal path
        # for a failed terminal write without racing a concurrent re-enable.
        self._finalizing: set[str] = set()

    def register(self, check: BaseCheck, permanent: bool = False) -> None:
        """Register a check. Permanent checks cannot be unregistered."""
        # Replacing a registered check (a dynamic check's update re-sync) keeps
        # its fence: the check it fences is still to be disabled. Only a fresh
        # registration drops a stale fence left on an absent name — and only
        # when no finalization is in flight, since a disable→enable during
        # finalization must stay fenced until the terminal write completes.
        if check.name not in self._checks and check.name not in self._finalizing:
            self._fenced.discard(check.name)
        # A re-registration during finalization must re-apply the fence, since
        # unregister() may have run already (fence kept, but check absent).
        if check.name in self._finalizing:
            self._fenced.add(check.name)
        self._checks[check.name] = check
        # A fresh registration starts with no recorded outcome, so a stale
        # failure from an earlier check of the same name cannot leak into it.
        self._disabled_run_failures.pop(check.name, None)
        if permanent:
            self._permanent.add(check.name)
        logger.info("Registered heartbeat check: %s (permanent=%s)", check.name, permanent)

    def unregister(self, name: str) -> bool:
        """Unregister a check. Returns False if check is permanent."""
        if name in self._permanent:
            logger.warning("Cannot unregister permanent check: %s", name)
            return False
        # An unregistered check cannot start a run, so its fence is normally
        # moot — but if finalization is in flight, keep the fence so a
        # re-enable before finalization completes stays fenced.
        if name not in self._finalizing:
            self._fenced.discard(name)
        if name in self._checks:
            del self._checks[name]
            return True
        return False

    def fence(self, name: str) -> None:
        """Stop new runs of ``name`` from starting (in-flight runs continue)."""
        self._fenced.add(name)

    def unfence(self, name: str) -> None:
        """Let runs of ``name`` start again."""
        self._fenced.discard(name)

    def is_fenced(self, name: str) -> bool:
        """Whether new runs of ``name`` are fenced off."""
        return name in self._fenced

    def begin_finalization(self, name: str) -> None:
        """Mark a check's terminal node write as in progress.

        A disable followed by enable while finalization is in progress must
        not drop the fence — the check stays fenced until finalization
        completes successfully or fails.
        """
        self._fenced.add(name)
        self._finalizing.add(name)

    def end_finalization(self, name: str) -> None:
        """Mark a check's terminal node write as complete; unfence it."""
        self._finalizing.discard(name)
        self._fenced.discard(name)

    def begin_run(self, name: str) -> None:
        """Mark a run of ``name`` as in flight (call before ``check.run()``)."""
        self._in_flight[name] = self._in_flight.get(name, 0) + 1

    def end_run(
        self,
        name: str,
        succeeded: bool | None,
        *,
        self_disabled: bool = False,
    ) -> None:
        """Mark a run of ``name`` finished, after its stats are recorded.

        ``succeeded`` is None only for a run that was skipped at the
        execution boundary (no work ran). Callers pass False for any run that
        did not finish successfully — including one cancelled or raising —
        so an interrupted final run is never read as completion. A failure is
        kept only for a run that disabled its own check, since that run is the
        check's last; it lives until the DAG consumes it.
        """
        remaining = self._in_flight.get(name, 0) - 1
        if remaining > 0:
            self._in_flight[name] = remaining
        else:
            self._in_flight.pop(name, None)
        if self_disabled and succeeded is False:
            self._disabled_run_failures.pop(name, None)
            self._disabled_run_failures[name] = None
            # Evict oldest non-protected entries. Protected entries belong to
            # DAG checks that haven't consumed their failure yet — evicting
            # them would cause _sync_check_node to mark the node COMPLETED
            # instead of FAILED.
            while len(self._disabled_run_failures) > _MAX_RETAINED_DISABLED_RUN_FAILURES:
                for oldest in self._disabled_run_failures:
                    if oldest not in self._dag_protected:
                        del self._disabled_run_failures[oldest]
                        break
                else:
                    # All entries are protected; stop evicting to avoid an
                    # infinite loop. This is a transient state — DAG consumption
                    # or cancellation will unprotect and consume them.
                    break

    def is_in_flight(self, name: str) -> bool:
        """Whether a run of ``name`` has started and not yet finished."""
        return self._in_flight.get(name, 0) > 0

    def self_disabled_run_failed(self, name: str) -> bool:
        """Whether ``name`` disabled itself during a run that then failed."""
        return name in self._disabled_run_failures

    def consume_self_disabled_run_failure(self, name: str) -> None:
        """Drop the retained failure for ``name`` once it has been recorded."""
        self._disabled_run_failures.pop(name, None)

    def protect_from_eviction(self, name: str) -> None:
        """Mark ``name`` as DAG-associated so its failure entry is not evicted."""
        self._dag_protected.add(name)

    def unprotect_from_eviction(self, name: str) -> None:
        """Remove DAG protection from ``name``."""
        self._dag_protected.discard(name)

    def get_due_checks(self, now: datetime | None = None) -> list[BaseCheck]:
        """Get all checks that are due to run."""
        now = now or datetime.now(UTC)
        return [c for c in self._checks.values() if c.name not in self._fenced and c.is_due(now)]

    def get_check(self, name: str) -> BaseCheck | None:
        """Get a check by name."""
        return self._checks.get(name)

    def all_checks(self) -> list[BaseCheck]:
        """Return all registered checks."""
        return list(self._checks.values())

    def get_status(self) -> dict:
        """Get status of all registered checks."""
        return {
            name: {
                "active": check.active,
                "interval": check.interval,
                "last_run": check.last_run.isoformat() if check.last_run else None,
                "consecutive_failures": check.consecutive_failures,
                "max_failures": check.max_failures,
                "circuit_breaker_open": check.consecutive_failures >= check.max_failures,
                "permanent": name in self._permanent,
                "urgent_override": check.urgent_override,
            }
            for name, check in self._checks.items()
        }
