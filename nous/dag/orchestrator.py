"""F038: DAG Orchestrator — state machine that advances DAGs on each tick.

F087 invariants — three interacting lifetimes
---------------------------------------------
Most of the durability bugs found while building F087 came from confusing
these. Written down because the set of mutation sites is not obvious from any
single function, and each was discovered separately during review.

1. **DAG outcome (generation).** `execution_dags.delivery_generation` names
   WHICH terminal outcome a delivery is for. `retry_node` and `cancel_dag` do
   NOT take `self._lock`, so a retry can reactivate — and even re-complete —
   a DAG while `deliver()` is awaiting Telegram or a 120 s summary turn.
   Every delivery write (`mark_delivered`, `save_delivery_summary`,
   `bump_delivery_attempt`) is therefore fenced on the generation observed
   when the sweep loaded the DAG. Fencing on "terminal and undelivered" alone
   is NOT sufficient: a fast retry makes that predicate true again.

2. **Node attempt (`tokens_counted`).** The token claim is one-shot and PER
   ATTEMPT. Exactly three sites reset it, and each must call
   `_account_before_retry` FIRST, because the relaunch replaces `subtask_id`
   and an unbanked attempt then becomes unreachable forever:
     - `retry_node` — the directly retried node
     - `retry_node` — the selectively-unblocked downstream nodes
     - `_try_fix_failed_nodes` — the fix-stage retry branch

   When banking FAILS, ONLY the operator-initiated `retry_node` refuses (it
   raises, and the operator simply tries again). Every AUTOMATIC path —
   downstream descendants and the fix stage — proceeds with an ERROR log.
   Refusing on an automatic path trades a bookkeeping loss for a permanent
   availability loss: a descendant would be stranded, and the fix stage would
   defer every tick forever, leaving the parent 'failed' and the fix node
   non-terminal so `_check_dag_completion` could never finalize the DAG. Both
   are the exact failure class this change exists to remove, and both are
   strictly worse than an under-counted token total.

3. **Subtask settlement.** A node reaching a terminal status does NOT mean its
   subtask has. `cancel_dag`, failure propagation and the reaper all
   terminalize a node while the worker may still run (`SubtaskManager.cancel`
   bounds the leak, it does not preempt). Claims are only finalized for
   subtasks `_subtask_usage_settled` accepts; anything else stays retryable.

A recurring lesson across all three: two consecutive commits are a crash
window. Prefer one transaction, or a sweep that can resume from the
intermediate state.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from nous import cancel_provenance, worker_options
from nous.brain.intentions import stamp_is_internal
from nous.config import AUTO_APPROVAL_ACTOR, Settings, auto_approval_on
from nous.dag._workspace import assert_inside_root, compute_workspace_path
from nous.dag.approval import (
    BLOCKED_BY_APPROVAL,
    DEADLINE_ACTOR,
    DEDUP_PREFIX,
    DEFER_LABEL,
    AnswerResult,
    answer_values,
    approval_dedup_key,
    as_utc,
    build_card_summary,
    button_label,
    card_shown_chars,
    context_results,
    declined_retry_refusal,
    history_entry,
    label_of,
    node_id_from_dedup_key,
    notify_text,
    option_by_id,
    risk_line,
    stopped_at_approval,
    stopped_summary,
)
from nous.dag.attempts import archived_attempts
from nous.dag.schemas import (
    PREDECESSOR_EDGE_TYPES,
    SELF_COMPLETION_REFUSED,
    WAIT_EDGE_TYPES,
    DAGNodeStatus,
    DAGNodeType,
    LineageShellCheckRefused,
    effective_poll_interval,
    lineage_refuses_check,
    lineage_shell_check_message,
    self_completion_blocked,
)
from nous.dag.store import (
    _TERMINAL_DAG_STATUSES,
    DAG_CHECK_NAME_PREFIX,
    LIVE_DAG_STATUSES,
    MAX_ACTIVE_DAGS,
    TERMINAL_DAG_STATUSES,
    TERMINAL_NODE_STATUSES,
    DAGStore,
)
from nous.dag.waits import WaitOutcome, evaluate_wait, wait_for_problem
from nous.heart.subtasks import SubtaskQueueFull
from nous.heartbeat.dynamic import FINAL_RUN_FINDINGS_KEY, DynamicCheckLimitReached, render_findings
from nous.observability.github_verify import GitHubReader
from nous.storage.models import DAGNode, ExecutionDAG
from nous.team_task import PathRefused, _read_bytes
from nous.utils import agent_command_env, command_start, command_user, kill_process_group

if TYPE_CHECKING:
    from nous.dag.delivery import DAGResultDelivery
    from nous.events import EventBus
    from nous.heart.subtasks import SubtaskManager
    from nous.heartbeat.dynamic import DynamicCheckLoader

logger = logging.getLogger(__name__)

_RESULT_MAX_BYTES = 1024 * 1024  # of a node's result file

# Terminal statuses — nodes in these states won't be touched.
# F066.1: 'skipped' is a terminal state introduced by skip_and_continue
# fix action; it behaves like 'completed' for dependency resolution but
# is distinguished in telemetry.
_TERMINAL = TERMINAL_NODE_STATUSES

# F066.1: statuses that "resolve" a node for dependency-resolution
# purposes — i.e. _find_ready_nodes treats them as satisfied predecessors.
# `skipped` joins `completed` here because skip_and_continue says
# "proceed past this failure"; cascade-failed nodes are NOT in this set.
_RESOLVED = frozenset({"completed", "skipped"})

# Harness Phase 3 §3.3: statuses a node can still be moved out of by a cancel
# or a block. Derived from the enum so a new non-terminal status is included.
_NON_TERMINAL = frozenset(s.value for s in DAGNodeStatus) - _TERMINAL
# Statuses the dispatcher may move to 'ready' (wave-0 nodes are created ready).
_DISPATCHABLE = frozenset({"pending", "ready"})

# Columns answer_node / a re-read copy onto the tick's in-memory node.
_APPROVAL_ROW_FIELDS = (
    "status", "result", "error", "surface_id", "answer", "answered_by", "answered_at",
    "answer_source", "answer_deadline", "completed_at",
)

# awaiting_check holds no subtask-queue slot — the resource the gate protects —
# so a DAG polling a check does not count (spec §3.11).
_WORKING_NODE_STATUSES = frozenset({"ready", "running"})


def _is_working(dag: ExecutionDAG) -> bool:
    """A node ready or running. The counter rule (§3.11): a parked approval or
    an instant gate/callback leaves a DAG NOT working, so it takes no slot.

    Not the admission rule: store.parked_clause() also counts awaiting_check as
    work, because it asks a different question (does the DAG wait only on a
    person?) — this one asks whether the DAG holds a subtask-queue slot."""
    return any(n.status in _WORKING_NODE_STATUSES for n in dag.nodes)


def _has_approval(dag: ExecutionDAG) -> bool:
    """A DAG which can be returning from an owner wait must re-enter admission."""
    return any(n.node_type == "approval" or n.status == "awaiting_input" or
               getattr(n, "resume_proposal_id", None) for n in dag.nodes)

# Budget warning threshold (80%)
_BUDGET_WARNING_RATIO = 0.80

# Marker written to DAGNode.error when budget enforcement cancels a node.
# Load-bearing: _handle_budget_exceeded reads it back on later ticks to tell
# "enforcement already curtailed work on this DAG" from "nothing to curtail".
_BUDGET_CANCEL_ERROR = "Token budget exceeded"


def _subtask_usage_settled(subtask: object, grace_seconds: int) -> bool:
    """Whether a subtask's token counters will never change again.

    Only then is a one-shot claim over them safe. 'completed' and 'failed' are
    final. 'cancelled' is final only once the cancelled run has reported
    (#586): SubtaskManager.cancel does not stop a running worker, which stores
    its usage on the row when it unwinds (record_cancelled_usage, which also
    sets ``attempts``). A row cancelled before it started has no run to wait
    for, and a worker that died never reports, so the wait ends at the run's
    own timeout plus grace.
    """
    status = getattr(subtask, "status", None)
    if status in ("completed", "failed"):
        return True
    if status != "cancelled":
        return False
    started_at = getattr(subtask, "started_at", None)
    if started_at is None or (getattr(subtask, "attempts", 0) or 0) > 0:
        return True
    timeout = getattr(subtask, "timeout_seconds", None) or 0
    return datetime.now(UTC) > started_at + timedelta(seconds=timeout + grace_seconds)


# Node types whose work executes as a heart.subtasks row, and which therefore
# carry a subtask_id. Every F087 backstop — wall-clock reaper, token roll-up,
# status sync, cancellation confirmation — keys off this set rather than the
# literal "subtask", because F087's review repeatedly found one site fixed and
# a sibling missed. Adding a subtask-backed node type must mean editing this
# line and nothing else.
_SUBTASK_BACKED = frozenset({"subtask", "callback"})

# Where a DAG check's row records the node whose launch created it: a later
# launch of that node replaces only a check that carries the node's id.
_CHECK_OWNER_KEY = "dag_node_id"

# How many consecutive ticks the reaper will defer when it cannot confirm that
# cancellation took effect. Bounded so an orphaned row — whose worker died and
# will therefore never settle — is still eventually reaped, rather than
# re-creating the permanent 'running' wedge the reaper exists to prevent.
_MAX_REAP_CANCEL_RETRIES = 5


def _registry_run_in_flight(registry: object, name: str | None) -> bool:
    """Whether the heartbeat runner is mid-run on check ``name``.

    Identity checks (``is True`` / ``is False``) keep a stand-in registry
    without run tracking from reading as in flight or failed.
    """
    fn = getattr(registry, "is_in_flight", None)
    return bool(name) and callable(fn) and fn(name) is True


def _registry_disabled_run_failed(registry: object, name: str | None) -> bool:
    """Whether check ``name`` disabled itself during a run that then failed."""
    fn = getattr(registry, "self_disabled_run_failed", None)
    return bool(name) and callable(fn) and fn(name) is True


def _registry_final_run_failed(registry: object, name: str | None) -> bool:
    """Whether check ``name``'s self-disabling final run finished and failed.

    Shared by both check-node paths (_sync_check_node and the
    completion_check poll) so neither can accept a disabled check as worker
    completion while its last run's failure is still unrecorded.
    """
    return (
        registry is not None
        and not _registry_run_in_flight(registry, name)
        and _registry_disabled_run_failed(registry, name)
    )


def _registry_consume_disabled_run_failure(registry: object, name: str | None) -> None:
    """Release the registry's retained failure for ``name`` once recorded."""
    fn = getattr(registry, "consume_self_disabled_run_failure", None)
    if name and callable(fn):
        fn(name)
    # Also unprotect since the failure is consumed or the node is done.
    _registry_unprotect_from_eviction(registry, name)


def _registry_protect_from_eviction(registry: object, name: str | None) -> None:
    """Mark ``name`` as DAG-associated so its failure entry isn't evicted."""
    fn = getattr(registry, "protect_from_eviction", None)
    if name and callable(fn):
        fn(name)


def _registry_unprotect_from_eviction(registry: object, name: str | None) -> None:
    """Remove DAG protection from ``name``."""
    fn = getattr(registry, "unprotect_from_eviction", None)
    if name and callable(fn):
        fn(name)


def _can_pass(exc: BaseException) -> bool:
    """Whether a launch that raised ``exc`` is worth another try. The server's
    SQLSTATE decides when there is one: a lost connection (class 08), a
    transaction the server rolled back, such as a deadlock (40), the server
    short of resources (53), a lock or statement timeout (55P03, 57014) and the
    server going away (57P0x) can pass; any other is final. An error without
    one can pass only when the connection was lost or never obtained: a
    database error on a connection SQLAlchemy then invalidated (it saw the
    connection closed), the pool's timeout, or an OSError, which is how the
    driver fails to open a connection (refused, unreachable, timed out). Any
    other error without a SQLSTATE is final."""
    sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
    if sqlstate:
        return sqlstate[:2] in ("08", "40", "53") or sqlstate in ("55P03", "57014") or sqlstate.startswith("57P0")
    if isinstance(exc, DBAPIError):
        return exc.connection_invalidated
    return isinstance(exc, (PoolTimeoutError, OSError))


# Completion check polling
_CHECK_CMD_TIMEOUT = 10.0  # Hard timeout per check command invocation
# Typed waits for lineage DAGs: the built-in PR check in a lineage DAG runs as
# argv (no shell) with an environment built from scratch: the variables it
# reads, PATH, and what an HTTPS client may need in a development shell. No
# PYTHONPATH: sys.executable already finds nous, and nothing else may change
# what the interpreter loads.
_TYPED_CHECK_ENV_PASSTHROUGH = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
)

# Grace period before a 'ready' node in a running DAG is demoted to 'pending'
# so the tick loop can pick it up. Wave-0 nodes normally transition immediately
# via start_dag(); this constant covers the case where that path was bypassed.
_STALE_READY_GRACE_SECONDS = 300
DAG_STATUS_BASE_DIR = Path(tempfile.gettempdir()) / "nous-workspace" / "dag-status"

# Typed waits for lineage DAGs: the GitHub reader of a DAG's pr waits. Its I/O
# runs under the tick lock, so each request is short; a rate limit backs every
# pr wait off for a while (_poll_wait_nodes).
_WAIT_GITHUB_TIMEOUT = 5.0
_WAIT_GITHUB_CALL_CAP = 20  # a DAG has at most 10 nodes, and a pr wait asks at most twice a poll
_WAIT_GITHUB_BACKOFF = timedelta(minutes=15)

CheckStatus = Literal["success", "failed", "pending"]


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Result of a completion_check command invocation."""

    status: CheckStatus
    detail: str = ""


class DAGOrchestrator:
    """Advances DAGs through their lifecycle on each heartbeat tick."""

    def __init__(
        self,
        store: DAGStore,
        subtask_mgr: SubtaskManager | None = None,
        dynamic_loader: DynamicCheckLoader | None = None,
        bus: EventBus | None = None,
        *,
        settings: Settings,
        llm_client: object | None = None,
        delivery: DAGResultDelivery | None = None,
        surface_service: Any | None = None,
        persona_resolver: Callable[[str], Awaitable[worker_options.Persona]] | None = None,
    ) -> None:
        self._store = store
        self._subtask_mgr = subtask_mgr
        self._dynamic_loader = dynamic_loader
        self._bus = bus
        self._settings = settings
        # F066.1 Phase 1.5: optional LLM client for fix-node free-form dispatch.
        # When None or when settings.dag_fix_llm_dispatch_enabled=False, the
        # orchestrator falls back to fix_executor.choose_action (rule-based,
        # Phase 1 behavior).
        self._llm_client = llm_client
        # F087: optional result-delivery collaborator. None disables the
        # sweep entirely (the orchestrator still runs, DAGs still finish —
        # they just aren't announced).
        self._delivery = delivery
        # Harness Phase 3: pushes and closes approval cards. Passed at
        # construction (main.py builds SurfaceService first) — None means the
        # companion is off and dag_create refuses approval nodes.
        self._surface_service = surface_service
        # F123: a persona by its name, at each launch of a node that names one; dag_create reads it too.
        self.persona_resolver = persona_resolver
        # Harness Phase 3 §3.11: DAGs the dispatch gate held on the LAST tick
        # (rebuilt every tick, so a DAG cancelled while held drops out), each
        # mapped to whether a person has already approved one of its steps,
        # and the working count it saw — read by dag_manage via held_reason().
        self._held: dict[UUID, bool] = {}
        self._held_this_tick: dict[UUID, bool] = {}
        self._working_count = 0
        # F087: set True by whoever installs the tick. Explicit rather than
        # inferred from last_tick_at, which would false-negative during the
        # first tick interval. dag_create refuses when this is False so the
        # agent never creates a DAG that can never advance.
        self.clock_wired = False
        self.last_tick_at: datetime | None = None
        self._lock = asyncio.Lock()
        # F087 (@codex P2 on 9c8cf74): the delivery sweep does slow EXTERNAL
        # I/O — a Telegram round-trip, and up to
        # dag_delivery_agent_summary_timeout_seconds per DAG for an authored
        # summary, times dag_delivery_batch_size DAGs. It must not sit inside
        # `_lock`, which exists to serialize fast state-machine work: holding
        # that for minutes blocks start_dag(), so dag_create hangs after
        # inserting its DAG, and stalls the whole tick loop. Deliveries still
        # serialize against each other on their own lock so a DAG cannot be
        # announced twice by overlapping sweeps.
        self._delivery_lock = asyncio.Lock()
        # Strong reference to the detached sweep so it cannot be GC'd mid-flight.
        self._delivery_task: asyncio.Task | None = None
        # Per-node count of reaps deferred because cancellation could not be
        # confirmed. Bounded by _MAX_REAP_CANCEL_RETRIES; cleared whenever the
        # node settles. In-memory only — a restart resets it, which is benign
        # (the reap simply gets a fresh set of attempts).
        self._reap_defer_counts: dict = {}
        # Audit DG-4 (review P2): in-memory per-node deferral counter so a node
        # that keeps hitting a saturated subtask/check pool can't bounce
        # ready<->pending forever invisibly (a perpetually-pending node never
        # enters 'running', so stall detection never fires). After the cap it
        # fails with a clear error. Counts reset on a successful launch and on
        # process restart (a benign backstop reset).
        self._defer_counts: dict = {}
        # A subtask a launch created and could not stop (its cancel failed),
        # by node: the node's next launch takes it out, stops it first and
        # starts another only if it never ran. Lost on a restart, like the
        # counts.
        self._unstopped_subtasks: dict = {}
        # Typed waits: how a pr wait's GitHub reader is built (tests set it),
        # and until when every pr wait is left alone after GitHub answered a
        # rate limit. In memory: a restart asks again once.
        self._github_reader_factory: Callable[[], GitHubReader] | None = None
        self._github_backoff_until: datetime | None = None

    @property
    def approvals_wired(self) -> bool:
        """Harness Phase 3: approval cards can be pushed (the clock_wired pattern)."""
        return self._surface_service is not None

    # Backstop: ~this many consecutive deferrals (ticks) of a saturated pool
    # before a node is failed rather than deferred again.
    _MAX_DEFERRALS = 30

    async def _defer_node(
        self, node: DAGNode, dag: ExecutionDAG, reason: str, *, backstop: str = "still saturated"
    ) -> None:
        """Demote a node to 'pending' on transient resource saturation, with a
        backstop cap (DG-4 / review P2) so a never-draining pool surfaces as a
        failure instead of an invisible infinite ready<->pending bounce.
        ``backstop`` names what was still wrong when the cap is hit (F099: an
        unreadable lineage is not saturation)."""
        count = self._defer_counts.get(node.id, 0) + 1
        self._defer_counts[node.id] = count
        if count >= self._MAX_DEFERRALS:
            self._defer_counts.pop(node.id, None)
            # Harness Phase 3 §3.3: conditional — a cancel_dag that landed
            # meanwhile keeps its 'cancelled'.
            error = f"{reason} — {backstop} after {count} deferrals"
            if await self._store.transition_node(
                node.id, from_statuses={"ready", "pending"}, status="failed", error=error
            ):
                node.status, node.error = "failed", error
            logger.warning(
                "DAG %s node %s FAILED after %d deferrals: %s",
                dag.id, node.name, count, reason,
            )
            return
        # Conditional (§3.3): a deferral must never resurrect a node that
        # cancel_dag cancelled after the tick loaded it.
        if await self._store.transition_node(
            node.id, from_statuses={"ready"}, status="pending"
        ):
            node.status = "pending"
        log = logger.warning if count >= 10 else logger.info
        log(
            "Deferring node %s in DAG %s (attempt %d) — %s; retry next tick",
            node.name, dag.id, count, reason,
        )

    async def _mark_ready_and_launch(self, node: DAGNode, dag: ExecutionDAG) -> None:
        """Mark a node ready and launch it, conditionally (spec §3.3).

        The ready write was blind at four sites: a cancel_dag landing between
        the tick's load and this write had its 'cancelled' overwritten and the
        node launched inside a DAG being cancelled.
        """
        if not await self._store.transition_node(
            node.id,
            from_statuses=_DISPATCHABLE,
            dag_statuses=LIVE_DAG_STATUSES,
            status="ready",
        ):
            logger.info(
                "Node %s in DAG %s changed state before launch — not launched",
                node.name, dag.id,
            )
            return
        node.status = "ready"
        try:
            await self._launch_node(node, dag)
        except Exception:
            logger.exception("Failed to launch node %s in DAG %s", node.name, dag.id)

    async def _cancel_one(self, node: DAGNode, error: str) -> bool:
        """Cancel one node's primitive, then its row — conditionally (§3.3).

        The row write loses to any writer that already moved the node to a
        terminal status (a completion, an answer), so a cancellation can no
        longer overwrite an outcome that landed after the caller's load.
        """
        await self._cancel_node(node)
        won = await self._store.transition_node(
            node.id, from_statuses=_NON_TERMINAL, status="cancelled", error=error
        )
        # Terminal either way: a lost write lost to another terminal writer.
        self._release_check(node)
        if won:
            node.status = "cancelled"
            node.error = error
            if node.node_type == "approval":
                # The card is the approval's only primitive; close it after the
                # win so an answer that landed first keeps its card (§3.7).
                await self._close_card(None, node_id=node.id)
        return won

    async def _finish_launch(self, node: DAGNode, *, status: str, **values: object) -> bool:
        """A launch-path terminal write (an instant completion or a launch
        failure), conditional on the node still being dispatchable (§3.3)."""
        if await self._store.transition_node(
            node.id, from_statuses=_DISPATCHABLE, status=status, **values
        ):
            node.status = status
            # Mirror the rest of the write too: later steps read the in-memory node.
            for column in ("error", "result", "completed_at"):
                if column in values:
                    setattr(node, column, values[column])
            return True
        return False

    def _costs_nothing(self, node: DAGNode) -> bool:
        """Never held by the gate: parking an approval takes no subtask, a gate
        auto-passes, a wait runs no model, and a callback executes nothing
        while its flag is off."""
        return node.node_type in ("approval", "gate", "wait") or (
            node.node_type == "callback" and not self._settings.dag_callback_execution_enabled
        )

    def held_reason(self, dag_id: UUID) -> str | None:
        """Why a held DAG has not moved yet (§3.11). "approved" only once a
        person has approved one of its steps — the gate also holds a DAG with
        an approval node in a gap BEFORE that question is answered."""
        if dag_id not in self._held:
            return None
        slot = (
            f"waiting for a free slot "
            f"({self._working_count}/{MAX_ACTIVE_DAGS} DAGs working)"
        )
        return f"approved — {slot}" if self._held[dag_id] else slot

    async def add_check_tokens(self, metadata: dict, tokens: int) -> bool:
        """F099 spec 4.6: add one run's tokens of a lineage check to its DAG's ``tokens_consumed``.

        A DAG check node's usage was counted only in the heartbeat's daily total, so a lineage check that
        keeps running never reached its root's token budget. ``metadata`` is the check's row metadata,
        whose ``dag_node_id`` (``_CHECK_OWNER_KEY``) names its node. A relative increment, so never
        retried. False when there is nothing to add or nowhere to add it.
        """
        if tokens <= 0:
            return False
        try:
            node_id = UUID(str(metadata.get(_CHECK_OWNER_KEY)))
        except (TypeError, ValueError):
            return False
        found = await self._store.get_node_with_dag_status(node_id)
        if found is None:
            return False
        node, _dag_status = found
        await self._store.update_dag_tokens(node.dag_id, tokens)
        return True

    async def tick(self) -> int:
        """Advance all active DAGs. Returns number of DAGs processed.

        Protected by a lock to prevent concurrent tick races.
        """
        async with self._lock:
            self.last_tick_at = datetime.now(UTC)
            dags = await self._store.get_active_dags()  # oldest first
            # Harness Phase 3 §3.11: resuming parked DAGs is admission-
            # controlled at dispatch. Parked DAGs do not count at creation, so
            # answering many at once could put up to MAX_ACTIVE_DAGS + the
            # parked cap to work together, overflow the agent-wide subtask
            # queue, and fail approved nodes after _MAX_DEFERRALS. The pre-
            # pass runs only when a loaded DAG has an approval node — without
            # one, creation already keeps the working set at the limit, and
            # every DAG dispatches exactly as before.
            gated = any(_has_approval(d) for d in dags)
            working = sum(1 for d in dags if _is_working(d)) if gated else 0
            self._working_count = working
            self._held_this_tick = {}
            for dag in dags:
                was_working = _is_working(dag)
                # Only a DAG with an approval node is ever held: a DAG without
                # one keeps today's scheduling even while another waits on a
                # person (between waves, after a deferral, after a retry).
                may_start = (
                    not gated
                    or was_working
                    or not _has_approval(dag)
                    or working < MAX_ACTIVE_DAGS
                )
                try:
                    await self._advance_dag(dag, may_start=may_start)
                except Exception:
                    logger.exception("Error advancing DAG %s", dag.id)
                # Counter rule: count a DAG only if it now has real work. A
                # DAG that finished this tick frees its slot on the next one.
                # "Working" is re-counted every tick, so an approval DAG
                # between waves (nothing ready/running at tick start) can be
                # held too, not only a resumed one — oldest first, benign.
                if gated and not was_working and _is_working(dag):
                    working += 1
                    self._working_count = working
            # Fresh each tick: a DAG cancelled while held is never advanced
            # again, and must not keep reporting "waiting for a free slot".
            self._held = self._held_this_tick
            await self._sweep_leaked_approval_cards()

        # F087: drain terminal-but-undelivered DAGs. Deliberately outside the
        # per-DAG loop above, which only sees pending/running rows — a DAG that
        # reached terminal on an earlier tick (or before a restart) is picked
        # up here and nowhere else.
        #
        # Also deliberately OUTSIDE `_lock` (@codex P2 on 9c8cf74): this does
        # slow external I/O, and holding the state-machine lock across it made
        # dag_create hang and stalled the tick loop. `_delivery_lock` keeps
        # sweeps from overlapping each other without blocking anything else;
        # when one is still in flight the next tick simply skips it rather
        # than queueing ticks behind a two-minute summary turn.
        # @codex P2 on ad857d0: releasing `_lock` was not enough. HeartbeatRunner
        # ._loop does `await self.dag_orchestrator.tick()`, so awaiting the sweep
        # HERE still stalls every later heartbeat phase — DAG advancement,
        # reaping, dynamic check sync, digest, tuning — for as long as the
        # external I/O takes. The sweep is detached instead: the tick returns as
        # soon as the state machine is done, and delivery proceeds on its own
        # task. `_delivery_lock` still prevents overlapping sweeps, so a DAG is
        # never announced twice.
        if self._delivery_lock.locked():
            logger.debug("F087: delivery sweep already in flight — skipping")
        else:
            # Keep a reference: a bare create_task can be garbage-collected
            # mid-flight, which would silently drop the notification.
            self._delivery_task = asyncio.create_task(self._run_delivery_sweep())

        # codex P2 round 4: reconciliation sweep for leaked heartbeat checks.
        # Unlike the delivery sweep above, this is pure fast DB-only work (no
        # LLM turn, no Telegram HTTP call) — comparable in cost to the
        # per-DAG advancement already inside `_lock`, so it runs inline
        # rather than detached. Awaited directly, still outside `_lock`
        # since it isn't part of any single DAG's state machine.
        await self._sweep_leaked_heartbeat_checks()
        await self._sweep_unclaimed_tokens()

        return len(dags)

    _APPROVAL_SWEEP_BATCH = 20

    async def _sweep_leaked_approval_cards(self) -> None:
        """Harness Phase 3 §3.7: retire approval cards whose node moved on,
        and cancel waiting nodes stranded in a DAG that has ended.

        Modelled on _sweep_leaked_heartbeat_checks but run INSIDE `_lock`: it
        must never interleave with a launch between push and link. A card
        whose node is unlinked (surface_id NULL) is left alone — push and link
        own it, and it may be the card just pushed.
        """
        now = datetime.now(UTC)
        # Node-driven: a stranded node may have no card at all.
        try:
            stranded = await self._store.awaiting_input_nodes_in_terminal_dags(
                limit=self._APPROVAL_SWEEP_BATCH
            )
        except Exception:
            logger.exception("Error listing stranded approval nodes")
            stranded = []
        for node in stranded:
            try:
                if await self._store.transition_node(
                    node.id,
                    from_statuses={"awaiting_input"},
                    dag_statuses=TERMINAL_DAG_STATUSES,
                    status="cancelled",
                    error="DAG ended while waiting",
                    completed_at=now,
                ):
                    if node.node_type == "approval":
                        await self._close_card(None, node_id=node.id)
            except Exception:
                logger.exception("Error retiring stranded approval node %s", node.id)
        if self._surface_service is None:
            return
        # Card-driven: EVERY live DAG card — a bounded page would fill with
        # healthy cards once the parked cap is reached and never reach the
        # leaked ones. Keys map to nodes in Python (SQLite stores UUIDs
        # without dashes, so an SQL text join would differ from Postgres).
        try:
            cards = await self._surface_service.live_cards_by_prefix(DEDUP_PREFIX)
        except Exception:
            logger.exception("Error listing live approval cards")
            return
        for surface_id, dedup_key in cards:
            # One card's transient error must not end the tick: the F087
            # delivery sweep and the check reconciliation run after this.
            try:
                await self._retire_card_if_leaked(surface_id, dedup_key, now)
            except Exception:
                logger.exception("Error sweeping approval card %s", surface_id)

    async def _retire_card_if_leaked(self, surface_id: str, dedup_key: str, now: datetime) -> None:
        node_id = node_id_from_dedup_key(dedup_key)
        loaded = await self._store.get_node_with_dag_status(node_id) if node_id else None
        if loaded is None:
            await self._close_card(surface_id)
            return
        node, dag_status = loaded
        if node.status != "awaiting_input":
            await self._close_card(surface_id)
        elif dag_status not in LIVE_DAG_STATUSES:
            if await self._store.transition_node(
                node.id,
                from_statuses={"awaiting_input"},
                dag_statuses=TERMINAL_DAG_STATUSES,
                status="cancelled",
                error="DAG ended while waiting",
                completed_at=now,
            ):
                await self._close_card(surface_id)
        elif node.surface_id is not None and node.surface_id != surface_id:
            await self._close_card(surface_id)

    async def _sweep_leaked_heartbeat_checks(self) -> None:
        """Re-issue disable for terminal check-nodes whose heartbeat check
        is still enabled — the at-least-once backstop for
        _cancel_heartbeat_check / _cancel_node / skip_and_continue, all of
        which can leave a check registered (worse with urgent=True, exempt
        from quiet hours, so it keeps burning LLM turns on a DAG that has
        already finished).

        No delivered_at-style column or attempt/error bookkeeping, unlike
        F087's delivery sweep: manage_check(action="disable") has no
        externally-visible side effect, so retrying it on an already-
        disabled check is a harmless no-op. The store query's own
        ``enabled == True`` predicate is what makes this self-limiting —
        see get_terminal_check_nodes_with_enabled_heartbeat's docstring.
        """
        if not self._dynamic_loader:
            return
        try:
            nodes = await self._store.get_terminal_check_nodes_with_enabled_heartbeat(
                limit=self._settings.dag_check_reconciliation_batch_size
            )
        except Exception:
            logger.exception("Error querying leaked heartbeat checks")
            return
        for node in nodes:
            try:
                await self._dynamic_loader.manage_check(
                    action="disable", name=node.check_name
                )
            except Exception:
                logger.debug(
                    "Reconciliation sweep could not disable check %s for "
                    "node %s — will retry next tick",
                    node.check_name, node.name,
                )

    async def _sweep_unclaimed_tokens(self) -> None:
        """#586: claim the tokens of a node whose subtask settled after its DAG ended.

        Every other reconciliation runs for a live DAG or before delivery, but
        a run cancelled with its DAG reports its usage only when it unwinds,
        up to its whole timeout later. Fast DB-only work like the heartbeat
        sweep above, so inline. The window is the longest a run can still
        report: the node timeout ceiling plus grace.
        """
        if not self._subtask_mgr:
            return
        since = datetime.now(UTC) - timedelta(
            seconds=self._settings.dag_node_max_timeout + self._settings.dag_node_timeout_grace_seconds
        )
        try:
            dags = await self._store.get_terminal_dags_with_unclaimed_tokens(
                since,
                delivered_only=self._settings.dag_result_delivery_enabled,
                limit=self._settings.dag_delivery_batch_size,
            )
        except Exception:
            logger.exception("F087: could not query terminal DAGs with unclaimed tokens")
            return
        for dag in dags:
            try:
                await self._reconcile_token_accounting(dag)
            except Exception:
                logger.exception("F087: token reconciliation failed for terminal DAG %s", str(dag.id)[:8])

    async def _run_delivery_sweep(self) -> None:
        """Body of the detached sweep. Never raises into the task."""
        async with self._delivery_lock:
            try:
                await self._deliver_terminal_dags()
            except Exception:
                logger.exception("F087: DAG delivery sweep failed")

    async def wait_for_delivery(self) -> None:
        """Await the in-flight detached sweep, if any.

        For tests and orderly shutdown — the tick loop itself deliberately
        never waits on this.
        """
        task = self._delivery_task
        if task is not None and not task.done():
            await task

    # ------------------------------------------------------------------
    # F087: durable result delivery
    # ------------------------------------------------------------------

    async def _deliver_terminal_dags(self) -> None:
        """Deliver results for DAGs that finished but were never announced.

        Reaching terminal and being delivered are separate transitions, so a
        process that dies between them re-delivers here on the next tick.
        That makes delivery at-least-once rather than best-effort.

        Attempts are bounded: once a DAG has burned
        ``dag_delivery_max_attempts``, it is marked delivered with
        ``delivery_error`` set so the sweep stops retrying it forever, while
        the failure stays visible on the row instead of vanishing.
        """
        if not self._settings.dag_result_delivery_enabled:
            return
        if self._delivery is None:
            return

        dags = await self._store.get_undelivered_terminal_dags(
            limit=self._settings.dag_delivery_batch_size
        )
        for dag in dags:
            # Pin the outcome we are about to deliver. Every delivery write is
            # fenced on this, so if retry_node reactivates (and even re-
            # completes) the DAG while we await Telegram or a summary turn,
            # none of our writes can land on the newer outcome (@codex P1 on
            # e94cd42).
            generation = dag.delivery_generation

            # @codex P2 on a4e302b: _reconcile_token_accounting is reached only
            # via _advance_dag, and tick() runs that only for pending/running
            # DAGs. If accounting was unavailable on the completion tick,
            # _check_dag_completion terminalized the DAG immediately after and
            # the promised next-tick retry never ran — leaving the total, the
            # budget verdict and the announced summary permanently low. This is
            # the last point before the number is published, so reconcile here
            # too. Cheap: it no-ops once every node carries tokens_counted.
            try:
                accounted = await self._reconcile_token_accounting(dag)
            except Exception:
                logger.warning(
                    "F087: pre-delivery token reconciliation raised for DAG %s",
                    str(dag.id)[:8], exc_info=True,
                )
                accounted = False

            # @codex P2 on 2e27143: delivering leaves the DAG out of every
            # future sweep, so a total published while still incomplete can
            # never be corrected. Defer to give reconciliation another tick —
            # but only while attempts remain, because an unannounced DAG is a
            # worse outcome than a slightly low token count. The final attempt
            # always publishes.
            if not accounted:
                cap = self._settings.dag_delivery_max_attempts
                if dag.delivery_attempts + 1 < cap:
                    await self._record_delivery_failure(
                        dag, generation,
                        "token reconciliation incomplete — deferring",
                    )
                    continue
                logger.warning(
                    "F087: delivering DAG %s with an incomplete token total "
                    "after %d attempts — the notification matters more",
                    str(dag.id)[:8], dag.delivery_attempts,
                )

            try:
                outcome = await self._delivery.deliver(dag)
            except Exception as exc:
                # deliver() is written not to raise, so reaching here means a
                # genuine bug rather than a failed leg. Treat it as an
                # attempt so a persistent crash still hits the cap.
                logger.exception(
                    "F087: delivery raised for DAG %s", str(dag.id)[:8]
                )
                await self._record_delivery_failure(
                    dag, generation, f"delivery error: {exc}"
                )
                continue

            # Bank an agent-authored summary BEFORE recording the outcome, so
            # a crash in between still leaves the expensive LLM turn paid for
            # exactly once (@codex P2 on da5dc06).
            if outcome.summary_authored and outcome.summary:
                try:
                    await self._store.save_delivery_summary(
                        dag.id, generation, outcome.summary
                    )
                except Exception:
                    logger.warning(
                        "F087: could not cache delivery summary for DAG %s — "
                        "a retry will regenerate it",
                        str(dag.id)[:8], exc_info=True,
                    )

            if outcome.delivered:
                if await self._store.mark_delivered(dag.id, generation):
                    logger.info(
                        "F087: delivered DAG %s (%s) via %s",
                        str(dag.id)[:8],
                        dag.status,
                        ", ".join(leg.name for leg in outcome.legs if leg.ok)
                        or "no legs",
                    )
                else:
                    # Fence rejected the write: retry_node reactivated this DAG
                    # while deliver() was awaiting. The notification for the
                    # PREVIOUS outcome already went out, which is correct; the
                    # retry will be announced on its own when it terminalizes.
                    logger.info(
                        "F087: DAG %s was reactivated mid-delivery — the "
                        "previous outcome was announced, the retry will be "
                        "announced separately",
                        str(dag.id)[:8],
                    )
            else:
                await self._record_delivery_failure(
                    dag, generation, outcome.failure_detail
                )

    async def _record_delivery_failure(
        self, dag: ExecutionDAG, generation: int, detail: str
    ) -> None:
        """Bump the attempt counter, giving up loudly once the cap is hit.

        Fenced on `generation` like every other delivery write: a failure
        belonging to a superseded outcome must not burn an attempt on, or
        park a stale error against, the outcome that replaced it.
        """
        attempts = await self._store.bump_delivery_attempt(
            dag.id, generation, detail
        )
        if attempts == 0:
            # Fence rejected it — this delivery was superseded mid-flight.
            logger.info(
                "F087: discarding a delivery failure for superseded DAG %s "
                "outcome (generation %d): %s",
                str(dag.id)[:8], generation, detail,
            )
            return
        cap = self._settings.dag_delivery_max_attempts
        if attempts >= cap:
            await self._store.mark_delivered(
                dag.id, generation,
                error=f"gave up after {attempts} attempts — {detail}",
            )
            logger.error(
                "F087: giving up on delivering DAG %s after %d attempts — %s",
                str(dag.id)[:8], attempts, detail,
            )
        else:
            logger.warning(
                "F087: delivery attempt %d/%d failed for DAG %s — %s",
                attempts, cap, str(dag.id)[:8], detail,
            )

    async def start_dag(self, dag_id: UUID) -> None:
        """Transition a pending DAG to running and launch wave-0 nodes."""
        async with self._lock:
            dag = await self._store.get_dag(dag_id)
            if dag is None:
                raise ValueError(f"DAG {dag_id} not found")
            if dag.status != "pending":
                raise ValueError(f"DAG {dag_id} is {dag.status}, expected pending")

            await self._store.update_dag_status(dag_id, "running")

            # Re-fetch to get updated status
            dag = await self._store.get_dag(dag_id)
            if dag is None:
                return

            # F064.2: route wave-0 launches through _dispatch_ready_nodes so
            # per-frame-type concurrency caps apply on the very first tick.
            # When the flag is off, the helper falls back to today's behavior
            # (launch every ready node). Per-node try/except inside the helper
            # also gives us the silent-failure P1-6 guarantee on this path.
            wave_zero = [n for n in dag.nodes if n.status == "ready"]
            await self._dispatch_ready_nodes(dag, wave_zero)

    async def cancel_dag(
        self, dag_id: UUID, reason: str = "cancelled", cancelled_by: dict | None = None
    ) -> None:
        """Cancel a DAG and all non-terminal nodes.

        ``cancelled_by`` is a ``cancel_provenance`` record of who cancelled it,
        stored in ``postmortem``; None stores nothing, and the outcome then
        names no one. Written unconditionally, so a tick that finalized the
        DAG 'cancelled' (with a harness record) between this call's load and
        its write is overwritten with the real actor; a tick that lands after
        it is refused (finalize_dag writes only a live DAG).
        """
        dag = await self._store.get_dag(dag_id)
        if dag is None:
            raise ValueError(f"DAG {dag_id} not found")

        # Don't cancel already-terminal DAGs.
        # @codex P2 on 2ccc026: 'partial' was missing here, and F087 makes that
        # omission consequential. partial IS terminal — it is in the delivery
        # sweep's domain — so cancelling one rewrote a terminal outcome without
        # bumping delivery_generation or clearing delivery state. An in-flight
        # delivery would then satisfy the generation fence and mark the newly
        # cancelled outcome delivered using the PARTIAL notification; and if
        # partial had already been delivered, the cancellation was never
        # announced at all.
        if dag.status in _TERMINAL_DAG_STATUSES:
            return

        for node in dag.nodes:
            if node.status not in _TERMINAL:
                # Harness Phase 3 §3.3: conditional — an outcome that landed
                # after this load (a completion, an answer) keeps its status.
                await self._cancel_one(node, reason)

        await self._store.update_dag_status(
            dag_id,
            "cancelled",
            result_summary=reason,
            postmortem=cancel_provenance.dag_postmortem(cancelled_by) if cancelled_by is not None else None,
        )

    async def retry_node(
        self, dag_id: UUID, node_name: str, *, allow_declined: bool = False
    ) -> None:
        """Reset a failed node to ready for re-execution."""
        dag = await self._store.get_dag(dag_id)
        if dag is None:
            raise ValueError(f"DAG {dag_id} not found")

        node = next((n for n in dag.nodes if n.name == node_name), None)
        if node is None:
            raise ValueError(f"Node '{node_name}' not found in DAG {dag_id}")
        if node.status != "failed":
            raise ValueError(f"Node '{node_name}' is {node.status}, expected failed")
        # Harness Phase 3 §3.10: a person's "no" stays a "no". The agent may
        # re-ask a question nobody answered (deadline), never one a person
        # declined — only the companion's dag.retry passes allow_declined.
        if (
            node.node_type == "approval"
            and node.answer_source == "companion"
            and not allow_declined
        ):
            raise ValueError(declined_retry_refusal(node_name))
        # F087: only 'failed'/'partial' DAGs are reactivated below, and
        # get_active_dags() serves only pending/running — so retrying a node
        # in a CANCELLED DAG used to report success while leaving the node
        # 'pending' in a DAG the tick loop never advances again. Refuse before
        # mutating anything. Reactivating instead would also resurrect the
        # downstream subtree via the selective-unblock loop, which is a
        # bigger semantic change than "retry this one node" asks for.
        if dag.status == "cancelled":
            raise ValueError(
                f"DAG {dag_id} is cancelled — retrying a node would leave it "
                "pending in a DAG that never advances. Cancellation is "
                "deliberate; create a new DAG instead."
            )

        # Bank the old attempt's tokens BEFORE clearing its claim and dropping
        # subtask_id below — afterwards they are unrecoverable (@codex P2).
        # Refuse the retry rather than lose them: this is an operator action,
        # and the failures that reach here are transient, so "try again" is a
        # far better outcome than a silently under-counted DAG.
        if not await self._account_before_retry(node, dag):
            raise ValueError(
                f"Could not record the previous attempt's token usage for "
                f"'{node_name}'. Retrying now would lose it — try again in a "
                "moment."
            )

        # @codex P2 on a616310: EVERY mutation below is collected and applied
        # in one transaction at the end. My previous attempt merely reordered
        # reactivation to the front, and codex was right that this only moved
        # the window: reactivation-last let the detached sweep announce an
        # outcome built from half-reset nodes, while reactivation-first let an
        # ordinary tick load a *running* DAG whose nodes were all still
        # terminal, re-finalize it via _check_dag_completion, and strand a
        # pending node inside a terminal DAG. The invalid state is the split
        # itself, so no ordering fixes it — only atomicity does.
        # Harness Phase 3 §3.3: every write is conditional on the status read
        # here — the retried node from {'failed'}, each unblock from
        # {'blocked','cancelled'} — and a lost primary rolls the retry back.
        # A failed resume still references the already counted worker until launch_resume commits.
        resuming = bool(getattr(node, "resume_proposal_id", None))
        reset: dict = {
            # was "ready" — _find_ready_nodes only checks "pending"
            "status": "pending",
            "error": None,
            "result": None,
            # A failed launch still has the confirmed checkpoint. Retry its remainder.
            "subtask_id": node.subtask_id if resuming else None,
            "check_name": None,
            "started_at": None,
            "completed_at": None,
            "check_attempts": 0,
            "last_check_at": None,
            "awaiting_check_at": None,
            # @codex P2 on b3c78c3: the token claim is PER ATTEMPT.
            # Leaving it set means the replacement subtask's terminal
            # sync loses the claim race against its own predecessor and
            # silently adds none of the retry's usage — permanently
            # under-reporting tokens_consumed and letting later waves
            # run past an enforced budget.
            "tokens_counted": resuming,
            # Migration 089: the columns above are the only record of how
            # the discarded attempt ended, so it is archived in this write.
            "attempt_history": archived_attempts(node, "retry", datetime.now(UTC)),
        }
        if node.node_type == "approval":
            # Harness Phase 3 §3.10: archive and clear the answer HERE, so a
            # retried node that never parks (cancelled, or failed by the
            # deferral cap) keeps no stale "declined"; the park write then
            # finds nothing to archive, so the entry is not duplicated.
            previous = history_entry(node)
            reset.update(
                answer=None, answered_by=None, answered_at=None, answer_source=None,
                surface_id=None,
                answer_history=[*(node.answer_history or []), previous]
                if previous is not None
                else node.answer_history,
            )
        primary: tuple[UUID, dict, frozenset[str]] = (node.id, reset, frozenset({"failed"}))
        unblocks: list[tuple[UUID, dict, frozenset[str]]] = []

        # Selectively unblock only nodes downstream of the retried node
        # that have no other failed predecessors
        dep_map: dict[str, set[str]] = {str(n.id): set() for n in dag.nodes}
        for edge in dag.edges:
            if edge.edge_type in PREDECESSOR_EDGE_TYPES or edge.edge_type == "cancel_cascade":
                dep_map[str(edge.to_node_id)].add(str(edge.from_node_id))

        # Forward reachability from retried node. on_failure too: a fix node
        # blocked with its parent (_propagate_failures) is unblocked with it,
        # and so is anything below the fix.
        adj: dict[str, list[str]] = {str(n.id): [] for n in dag.nodes}
        for edge in dag.edges:
            if edge.edge_type in WAIT_EDGE_TYPES or edge.edge_type == "cancel_cascade":
                adj[str(edge.from_node_id)].append(str(edge.to_node_id))

        reachable: set[str] = set()
        stack = [str(node.id)]
        while stack:
            nid = stack.pop()
            for child in adj.get(nid, []):
                if child not in reachable:
                    reachable.add(child)
                    stack.append(child)

        # IDs of nodes that are still failed (excluding the one being retried)
        still_failed = {
            str(n.id)
            for n in dag.nodes
            if n.status == "failed" and n.id != node.id
        }

        node_by_id = {str(n.id): n for n in dag.nodes}
        for nid in reachable:
            n = node_by_id[nid]
            if n.status not in ("blocked", "cancelled"):
                continue
            # Only unblock if no other failed predecessor exists
            other_failed_preds = dep_map[nid] & still_failed
            if not other_failed_preds:
                # tokens_counted reset for the same per-attempt reason as the
                # retried node above — a cancel_cascade node may have been
                # running (and consuming) when it was cancelled.
                # @codex P2 on d8b68bf: and for the same reason, its old
                # attempt must be banked FIRST. This is the third of the three
                # reset sites; the previous commit covered only two.
                if not await self._account_before_retry(n, dag):
                    # Descendants differ from the directly-retried node: there
                    # is no automatic second chance for them, so refusing here
                    # would STRAND a recoverable node permanently — trading a
                    # bookkeeping loss for an availability loss, in a change
                    # whose whole purpose is removing silent dead ends.
                    # Unblock anyway and make the loss loud instead of silent,
                    # which is the substance of the @codex objection.
                    logger.error(
                        "F087: unblocking node %s WITHOUT banking its previous "
                        "attempt's tokens — that usage is lost from the DAG "
                        "total, but stranding the node would be worse",
                        n.name,
                    )
                unblocks.append(
                    # Harness Phase 3 §3.9: clear started_at/completed_at as
                    # the direct retry does — _recover_stale_ready_nodes only
                    # takes `ready` nodes with started_at IS NULL, so a kept
                    # timestamp strands a node a crash leaves `ready`.
                    # A cancelled node may have run a subtask (cancel_cascade):
                    # archive that attempt before its error is cleared.
                    (n.id, {"status": "pending", "error": None,
                            "tokens_counted": bool(getattr(n, "resume_proposal_id", None)),
                            "started_at": None, "completed_at": None,
                            "attempt_history": archived_attempts(n, "unblock", datetime.now(UTC))},
                     frozenset({"blocked", "cancelled"}))
                )

        # One transaction: every node reset plus the status/generation/delivery
        # transition. No observer — tick loop or detached sweep — can see a DAG
        # whose status and node set disagree.
        applied = await self._store.apply_retry(
            dag_id,
            primary,
            unblocks,
            reactivate=dag.status in ("failed", "partial"),
        )
        if not applied:
            raise ValueError(
                f"Node '{node_name}' changed state while the retry was being "
                "prepared (another retry or an answer landed first) — nothing "
                "was changed."
            )

    # ------------------------------------------------------------------
    # Internal: DAG advancement
    # ------------------------------------------------------------------

    async def _advance_dag(self, dag: ExecutionDAG, *, may_start: bool = True) -> None:
        """Core state machine: sync → stall → budget → failures → launch → complete."""
        # 1. Sync node statuses from underlying primitives
        await self._sync_node_statuses(dag)

        # 1.5 Poll awaiting_check nodes
        await self._poll_awaiting_checks(dag)

        # 1.51 Typed waits: evaluate each parked wait node's wait_for.
        await self._poll_wait_nodes(dag)

        # 1.52 Harness Phase 3: approval deadlines and lost-card re-pushes.
        # Before the budget and failure steps, so a default applied here is
        # propagated on this same tick.
        await self._poll_awaiting_input(dag)

        # 1.55 F087: retry accounting for terminal nodes whose roll-up failed
        # transiently. Must precede the budget check below so a recovered
        # count is visible to enforcement on this very tick.
        await self._reconcile_token_accounting(dag)

        # 1.6 F087: wall-clock backstop. Runs before stall detection because
        # it is the coarser, unconditional bound — a node past its own
        # timeout plus grace is failed regardless of whether activity pings
        # were ever wired.
        if self._settings.dag_node_reaper_enabled:
            await self._reap_overrun_nodes(dag)

        # 1.7 F064.1: Stall detection. Runs after sync (so just-completed
        # nodes are no longer 'running') and before failure-propagation
        # (so a node marked stalled here cascades on the same tick).
        if self._settings.dag_stall_detection_enabled:
            await self._check_stalled_nodes(dag)

        # 2. Check token budget.
        # F087: tokens_consumed was structurally always 0 until the accounting
        # wiring in _sync_subtask_node landed, so this branch had never once
        # executed in production. Enforcement is therefore gated separately
        # from accounting — flipping both at once would start cancelling DAGs
        # for anyone who had set token_budget casually. The warning log runs
        # either way so operators can size budgets before enabling the cancel.
        if dag.token_budget:
            ratio = dag.tokens_consumed / dag.token_budget
            if ratio >= 1.0:
                if self._settings.dag_token_budget_enforcement_enabled:
                    logger.warning("DAG %s exceeded token budget", dag.id)
                    # Only stop advancing when enforcement actually took over.
                    # If it declined (nothing left to curtail), fall through so
                    # _check_dag_completion still finalizes the DAG — otherwise
                    # it would sit 'running' forever.
                    if await self._handle_budget_exceeded(dag):
                        return
                logger.warning(
                    "DAG %s exceeded token budget (%d/%d) — enforcement "
                    "disabled, letting it run",
                    dag.id, dag.tokens_consumed, dag.token_budget,
                )
            elif ratio >= _BUDGET_WARNING_RATIO:
                logger.info(
                    "DAG %s at %.0f%% of token budget", dag.id, ratio * 100
                )

        # 2.5. Recover orphaned wave-0 nodes that are stuck in 'ready' status
        # because start_dag() was bypassed or the dispatch failed silently.
        await self._recover_stale_ready_nodes(dag)

        # 2.7. F066.1: try to apply a fix to any node that just transitioned
        # to 'failed' BEFORE the cascade fires. A successful fix either
        # retries the parent (back to 'pending') or skips it (terminal
        # 'skipped') — in either case the cascade should not propagate.
        await self._try_fix_failed_nodes(dag)

        # 3. Propagate failures
        await self._propagate_failures(dag)

        # 4. Find and launch ready nodes (F064.2 dispatch with optional per-
        # frame caps; falls back to legacy behavior when flag is off).
        # Harness Phase 3 §3.11: a DAG held by the dispatch gate keeps its
        # costly ready nodes 'pending' this tick — no deferral is counted —
        # and still dispatches the ones that cost nothing (an approval's next
        # question, a gate, an inert callback).
        ready_nodes = self._find_ready_nodes(dag)
        if not may_start:
            held = [n for n in ready_nodes if not self._costs_nothing(n)]
            ready_nodes = [n for n in ready_nodes if self._costs_nothing(n)]
            if held:
                # "approved" is a person's answer; a default that applied is not one.
                self._held_this_tick[dag.id] = any(
                    n.node_type == "approval" and n.status == "completed" and n.answer_source == "companion"
                    for n in dag.nodes
                )
                logger.info(
                    "DAG %s holds %d ready node(s): %d of %d working slots in use",
                    dag.id, len(held), self._working_count, MAX_ACTIVE_DAGS,
                )
        await self._dispatch_ready_nodes(dag, ready_nodes)

        # 5. Check if DAG is complete
        await self._check_dag_completion(dag)

    async def _sync_node_statuses(self, dag: ExecutionDAG) -> None:
        """Sync running node statuses from underlying subtasks/checks."""
        for node in dag.nodes:
            if node.status != "running":
                continue

            if node.node_type in _SUBTASK_BACKED and node.subtask_id:
                await self._sync_subtask_node(node, dag)
            elif node.node_type == "check" and node.check_name:
                await self._sync_check_node(node)

    async def _account_before_retry(self, node: DAGNode, dag: ExecutionDAG) -> bool:
        """F087: bank the OLD attempt's tokens before its claim is reset.

        @codex P2 on e94cd42: both retry paths clear `tokens_counted` and then
        replace `subtask_id` with the retry's row (retry_node nulls it; the
        fix-stage relaunch overwrites it). If the previous attempt was never
        accounted — because its roll-up failed transiently, or because the
        subtask had not settled yet — reconciliation afterwards can only ever
        see the REPLACEMENT subtask, so the first attempt's tokens are lost
        from both the node and the DAG total for good.

        Returns whether it is SAFE to proceed with the reset.

        @codex P2 on 954ecce: this was previously best-effort — it returned
        without confirming, while callers cleared the claim and replaced
        `subtask_id` regardless, so a transient lookup or claim failure lost
        the attempt permanently. "Bookkeeping must not block the retry" was
        the wrong trade: silent permanent loss is worse than a retry the
        operator can simply issue again. Callers now refuse to reset on False.

        A MISSING subtask row returns True: that usage is genuinely
        unrecoverable rather than transiently unavailable, so blocking would
        wedge the retry forever with nothing to gain.
        """
        if node.tokens_counted or not node.subtask_id or not self._subtask_mgr:
            return True
        try:
            subtask = await self._subtask_mgr.get(node.subtask_id)
            if subtask is None:
                return True
            # A cancelled run that has yet to report its usage (#586) does not
            # hold the retry back, since it may run for its whole timeout: the
            # attempt is banked with the usage stored so far.
            if subtask.status not in ("completed", "failed", "cancelled"):
                # Not settled yet — its counters could still change, so
                # claiming now would freeze the wrong value (invariant 3).
                # Blocking the reset keeps the attempt reachable.
                logger.warning(
                    "F087: refusing to reset node %s — its previous subtask is "
                    "still %s, so that attempt's tokens are not final yet",
                    node.name, subtask.status,
                )
                return False
            await self._count_node_tokens(node, subtask, dag)
            # _count_node_tokens swallows its errors, so the flag is the only
            # honest confirmation that the claim actually landed.
            return node.tokens_counted
        except Exception:
            logger.warning(
                "F087: could not bank tokens for the previous attempt of node "
                "%s — refusing to reset so the attempt stays reachable",
                node.name, exc_info=True,
            )
            return False

    async def _reconcile_token_accounting(self, dag: ExecutionDAG) -> bool:
        """F087: re-attempt token accounting for terminal, unaccounted nodes.

        @codex P2 on 9ca8fcd: `_count_node_tokens` deliberately swallows its
        exceptions so a bookkeeping failure can't knock a node out of its
        status sync — but `_sync_subtask_node` then terminalizes the node, and
        later ticks only sync nodes still in 'running'. A single transient DB
        error therefore stranded that node's tokens permanently, under-
        reporting `tokens_consumed` and weakening budget enforcement.

        This sweep closes that hole: any terminal subtask node that still
        carries `tokens_counted=False` gets another attempt each tick. The
        claim is idempotent, so a node that already succeeded is skipped by
        the flag rather than re-added, and the sweep goes quiet once every
        node is accounted.

        Returns True when every terminal node is accounted for. The delivery
        sweep uses that to avoid publishing a total it knows is incomplete
        (@codex P2 on 2e27143) — an announcement made over a half-counted
        total can never be corrected. The one exception is a node whose
        cancelled run has yet to report its usage (#586): it is left unclaimed
        but does not count against the return, and _sweep_unclaimed_tokens
        claims it after delivery.
        """
        if not self._subtask_mgr:
            return True
        complete = True
        for node in dag.nodes:
            if node.status not in _TERMINAL or node.tokens_counted:
                continue
            if node.node_type not in _SUBTASK_BACKED or not node.subtask_id:
                continue  # gate/fix nodes never consume tokens
            try:
                subtask = await self._subtask_mgr.get(node.subtask_id)
            except Exception:
                logger.debug(
                    "F087: token reconciliation could not load subtask for "
                    "node %s; will retry next tick", node.name,
                )
                complete = False
                continue
            if subtask is None:
                # The subtask row is gone, so its usage is unknowable. Claim
                # with zero to stop retrying forever rather than leave the
                # sweep spinning on every tick for the life of the DAG.
                await self._count_node_tokens(
                    node, SimpleNamespace(tokens_in=0, tokens_out=0), dag
                )
            elif _subtask_usage_settled(subtask, self._settings.dag_node_timeout_grace_seconds):
                await self._count_node_tokens(node, subtask, dag)
            else:
                # @codex P2 on fa988e7: the node is terminal but its subtask
                # is still pending/running (or cancelled with its run yet to
                # report its usage, #586) — cancel_dag, failure propagation
                # and the reaper all mark a node terminal while the worker may
                # still be executing (SubtaskManager.cancel bounds the leak,
                # it does not preempt). Claiming now would freeze the CURRENT
                # counters as final and, because the claim is one-shot, no
                # later value could ever replace them. Leave it retryable.
                logger.debug(
                    "F087: node %s is terminal but its subtask is %s — "
                    "deferring the token claim until it settles",
                    node.name, subtask.status,
                )
                # #586: a cancelled run may take its whole timeout to report,
                # so it does not hold the DAG's notice back; the claim lands
                # later through _sweep_unclaimed_tokens.
                if subtask.status != "cancelled":
                    complete = False
                continue
            # _count_node_tokens swallows its own errors, so the flag it sets
            # is the only honest signal that the claim actually landed.
            if not node.tokens_counted:
                complete = False
        return complete

    async def _sync_subtask_node(
        self, node: DAGNode, dag: ExecutionDAG | None = None
    ) -> None:
        """Sync a subtask node's status from the subtask manager."""
        if not self._subtask_mgr:
            return

        subtask = await self._subtask_mgr.get(node.subtask_id)
        if subtask is None:
            # Subtask was deleted — treat as failure
            failed_at = datetime.now(UTC)
            await self._store.update_node(
                node.id,
                status="failed",
                error="Underlying subtask was deleted",
                completed_at=failed_at,
            )
            # Mirror what was written: later steps of this tick (the fix stage,
            # a reset's attempt archive) read the in-memory node.
            node.status, node.error, node.completed_at = "failed", "Underlying subtask was deleted", failed_at
            return

        # F087: roll the subtask's token usage into the DAG total. Keyed on
        # the SUBTASK reaching terminal rather than the node, so the
        # awaiting_check path (subtask done, node still polling a shell
        # command) is counted too — its tokens are already final. One call
        # site covers all four transitions below.
        # ``dag`` is None only when a caller invokes this helper directly
        # (tests); the tick path always threads it so the in-memory total
        # stays consistent with the row for the budget check later this tick.
        if subtask.status in ("completed", "failed") and dag is not None:
            await self._count_node_tokens(node, subtask, dag)

        # F061: outcome-aware branch. Inverse check (any non-"completed"
        # outcome fails the DAG node) rather than a closed set of failure
        # names — keeps the branch forward-compatible if a future PR adds
        # outcome enum values like timed_out_bootstrap, censor_blocked, etc.
        # ``final is None`` means a pre-flag row → falls through to legacy
        # status-based branching below.
        final = getattr(subtask, "final_outcome", None)
        if final == "incomplete_blocked" and dag is not None and node.node_type == DAGNodeType.subtask:
            from nous.brain.permission_resume import blocked_tool

            tool = blocked_tool(subtask)
            if tool and not node.undoable:
                if not await self._account_before_retry(node, dag):
                    return
                try:
                    if await self._store.park_worker(subtask, tool):
                        await self._refresh_node(node)
                        return
                except ValueError as exc:
                    logger.info("Cannot park %s: %s", node.id, exc)
        if final is not None and final != "completed":
            report = getattr(subtask, "report_jsonb", None) or {}
            blocked_reason = (
                report.get("blocked_reason")
                if final == "incomplete_blocked" and isinstance(report, dict)
                else None
            )
            error_msg = (
                f"subtask {final}: "
                f"{subtask.error or blocked_reason or 'no reason'}"
            )
            failed_at = datetime.now(UTC)
            await self._store.update_node(
                node.id,
                status="failed",
                error=error_msg,
                result=subtask.result,
                completed_at=failed_at,
            )
            node.status = "failed"
            node.error = error_msg
            node.result = subtask.result
            node.completed_at = failed_at
            return

        if subtask.status == "completed":
            if node.completion_check and node.completion_check.strip():
                # Subtask done but external process may still be running
                now = datetime.now(UTC)
                await self._store.update_node(
                    node.id,
                    status="awaiting_check",
                    result=subtask.result,
                    awaiting_check_at=now,
                )
                node.status = "awaiting_check"
                node.result = subtask.result
            else:
                done_at = datetime.now(UTC)
                await self._store.update_node(
                    node.id,
                    status="completed",
                    result=subtask.result,
                    completed_at=done_at,
                )
                node.status = "completed"
                node.result = subtask.result
                node.completed_at = done_at
        elif subtask.status == "failed":
            failed_at = datetime.now(UTC)
            error = subtask.error or "Subtask failed"
            await self._store.update_node(
                node.id,
                status="failed",
                error=error,
                completed_at=failed_at,
            )
            node.status, node.error, node.completed_at = "failed", error, failed_at

    async def _count_node_tokens(
        self, node: DAGNode, subtask: object, dag: ExecutionDAG
    ) -> None:
        """F087: add a finished subtask's tokens to its DAG's running total.

        `DAGStore.update_dag_tokens` existed since F038 but had no production
        caller, so `tokens_consumed` was structurally always 0 and the budget
        branch in `_advance_dag` could never fire. This is that missing call.

        `_sync_subtask_node` re-runs for the same node across ticks, so the
        claim and the roll-up happen together in
        `claim_and_add_node_tokens` — one transaction, so a crash between
        them cannot leave a node marked counted with nothing added (@codex P2
        on da5dc06).

        The in-memory `dag.tokens_consumed` is refreshed too. `_advance_dag`
        loaded `dag` BEFORE this sync ran, so without this the budget check
        later in the very same tick would read a stale total and dispatch the
        next wave despite the DAG having just gone over (@codex P2).

        Never raises: token accounting is bookkeeping, and losing a count
        must not knock a node out of its status sync.
        """
        try:
            tokens = int(getattr(subtask, "tokens_in", 0) or 0) + int(
                getattr(subtask, "tokens_out", 0) or 0
            )
            # Pin the claim to the attempt we actually read (@codex P2 on
            # ad857d0): a concurrent retry_node may have already banked this
            # attempt, reset the flag and swapped subtask_id, and re-claiming
            # from our stale snapshot would double-add it.
            claimed = await self._store.claim_and_add_node_tokens(
                node.id, node.dag_id, tokens,
                expected_subtask_id=node.subtask_id,
            )
            if not claimed:
                return  # already counted on an earlier tick
            node.tokens_counted = True
            node.tokens_used = tokens
            dag.tokens_consumed = (dag.tokens_consumed or 0) + tokens
        except Exception:
            logger.exception(
                "F087: token accounting failed for node %s", node.name
            )

    async def _final_run_result(self, check_name: str | None, fallback: str) -> str:
        """F099 Phase 0b: a completed check node's result is what its final run found.

        The heartbeat runner stores the findings on the check's row before
        the run ends (record_final_findings). No stored findings, or a row
        that cannot be read: the fixed text the node always had.
        """
        if not check_name or not self._dynamic_loader:
            return fallback
        try:
            metadata = await self._dynamic_loader.check_metadata(check_name)
        except Exception:
            logger.warning("Could not read the final-run findings of check %s", check_name, exc_info=True)
            return fallback
        items = metadata.get(FINAL_RUN_FINDINGS_KEY) if isinstance(metadata, dict) else None
        rendered = render_findings(items) if isinstance(items, list) else ""
        return f"Check findings (final run):\n{rendered}" if rendered else fallback

    async def _sync_check_node(self, node: DAGNode) -> None:
        """Sync a check node's status from the check registry."""
        if not self._dynamic_loader:
            return

        # When a shell completion_check is declared, it is the authoritative
        # gate for node completion. Transition to awaiting_check immediately
        # without waiting for the heartbeat check's lifecycle — the heartbeat
        # check is the LLM worker doing the node's actual work and keeps
        # running in parallel. Previously the hoist only occurred when the
        # heartbeat check was unregistered or inactive, which deadlocked nodes
        # created during quiet hours (check present+active, run_count=0,
        # never scheduled by runner.py:205).
        #
        # codex P1 round 4: deliberately does NOT stamp awaiting_check_at
        # here. Before this hoist existed, the equivalent write only ever
        # fired inside the check-is-None / not-check.active branches below
        # — i.e. only once the heartbeat worker had ALREADY finished. The
        # hoist moved that write to fire unconditionally at t=0 without
        # moving _poll_awaiting_checks' deadline computation with it, so
        # the completion-check timeout clock could burn through the
        # worker's own scheduling wait (interval_seconds, up to 300s) —
        # and Finding A/C's deferral, which waits for that same worker
        # evidence before trusting a passing shell check — before the
        # shell check was ever polled with a fair chance. Restoring the
        # pre-hoist semantic: _poll_awaiting_checks now stamps
        # awaiting_check_at itself, the first tick worker evidence is
        # established (see the comment there), not before.
        if node.completion_check and node.completion_check.strip():
            await self._store.update_node(node.id, status="awaiting_check")
            node.status = "awaiting_check"
            return

        registry = getattr(self._dynamic_loader, '_registry', None)
        # codex P1 (PR #656): the DAG tick runs on its own loop, so it can
        # observe a check that disabled itself mid-run — manage_check
        # unregisters it while the run is still executing tools, before the
        # runner records the run's outcome. Registry absence/inactivity only
        # means "will not run again"; completion is the RUN finishing, so
        # defer while a run is in flight and honor a failed final run.
        if registry is not None and _registry_run_in_flight(registry, node.check_name):
            return
        check = registry.get_check(node.check_name) if registry else None
        if (check is None or not check.active) and _registry_final_run_failed(
            registry,
            node.check_name,
        ):
            failed_at = datetime.now(UTC)
            await self._store.update_node(
                node.id,
                status="failed",
                error="Check disabled itself but its final run failed",
                completed_at=failed_at,
            )
            node.status, node.error, node.completed_at = (
                "failed", "Check disabled itself but its final run failed", failed_at,
            )
            # Consumed only after the failure is persisted, so a failed write
            # re-reads it next tick; consuming keeps the registry from
            # retaining one entry per finished DAG check forever.
            _registry_consume_disabled_run_failure(registry, node.check_name)
            return
        if check is None:
            # Check was unregistered — for DAG-managed checks this means
            # self-disable completed (DynamicCheckLoader unregisters on disable).
            result = await self._final_run_result(node.check_name, "Check completed (self-disabled)")
            done_at = datetime.now(UTC)
            await self._store.update_node(
                node.id,
                status="completed",
                result=result,
                completed_at=done_at,
            )
            node.status, node.result, node.completed_at = "completed", result, done_at
            # No failure to consume, but still unprotect the check.
            _registry_unprotect_from_eviction(registry, node.check_name)
            return

        # Use check.active to detect disabled checks (review fix)
        if not check.active:
            result = await self._final_run_result(node.check_name, "Check completed (disabled itself)")
            done_at = datetime.now(UTC)
            await self._store.update_node(
                node.id,
                status="completed",
                result=result,
                completed_at=done_at,
            )
            node.status, node.result, node.completed_at = "completed", result, done_at
            # No failure to consume, but still unprotect the check.
            _registry_unprotect_from_eviction(registry, node.check_name)

    async def _poll_awaiting_checks(self, dag: ExecutionDAG) -> None:
        """Poll completion_check commands for nodes in awaiting_check status."""
        # Typed waits for lineage DAGs: whether this DAG is internal_only, read
        # once per call and only for a node with a command. A failed read is
        # kept too, so no later node of the DAG runs its command this call.
        internal: bool | None = None
        lineage_unread = False
        for node in dag.nodes:
            if node.status != "awaiting_check":
                continue
            if getattr(node, "node_type", None) == "wait":
                # Its own poll (_poll_wait_nodes). The empty-command branch
                # below would complete it: a wait has no completion_check.
                continue

            cmd = node.completion_check
            if not cmd or not cmd.strip():
                # No valid check command — mark completed
                done_at = datetime.now(UTC)
                await self._store.update_node(
                    node.id, status="completed", completed_at=done_at,
                )
                node.status, node.completed_at = "completed", done_at
                self._release_check(node)
                continue

            # Typed waits for lineage DAGs: a lineage DAG may run no shell
            # completion_check, only the built-in PR check (run without a
            # shell). Rows written before this rule, or another way, are
            # refused here, before any worker-evidence, interval or run step.
            if lineage_unread:
                continue
            if internal is None:
                try:
                    internal = stamp_is_internal(await self._store.intention_lineage(dag.id))
                except Exception as e:
                    lineage_unread = True
                    # The exception type only: str(e) of a DB error carries the SQL statement.
                    logger.warning(
                        "Could not read the intention of DAG %s (%s); its completion checks wait for the next tick",
                        dag.id,
                        type(e).__name__,
                    )
                    continue
            if internal and lineage_refuses_check(cmd):
                logger.warning("DAG %s node %s: lineage DAG shell completion_check refused", dag.id, node.name)
                await self._finalize_awaiting_check_node(
                    node, status="failed", error=lineage_shell_check_message([node.name])
                )
                continue

            # codex P1 round 4: the completion-check deadline must not start
            # before the heartbeat worker can possibly have produced
            # evidence it ran — see _sync_check_node's hoist for why. Stamp
            # awaiting_check_at here instead, the FIRST tick evidence
            # exists. Checked on every tick — deliberately NOT gated on
            # completion_check_interval, which throttles the (possibly
            # expensive) shell command only; this is a cheap single-row
            # lookup, worth the freshness so phase 2's full window starts
            # as close to the true evidence moment as possible. Idempotent:
            # once set, never rechecked or overwritten while status stays
            # awaiting_check (retry_node's full reset is the only other
            # writer of this column).
            #
            # codex P1 round 5 (FINDING G — the earlier brief's "only gate
            # success" instruction was wrong): computed once here and
            # reused for the rest of this node's iteration — see below for
            # why re-checking per-branch was itself the bug.
            # codex P1 (PR #656 round 5): a check whose final run disabled
            # itself and then failed leaves enabled=False in the DB, which
            # _heartbeat_worker_has_run accepts as worker evidence. Honor the
            # retained failure first, as _sync_check_node does, so a passing
            # shell check cannot complete a node whose worker failed.
            if await self._fail_if_final_run_failed(node):
                continue

            worker_has_run = await self._heartbeat_worker_has_run(node)
            # codex P1 (PR #656 round 6): the run can finish — and fail —
            # while the helper above awaits the DB, after which the helper
            # sees the durable enabled=False row and returns True. Re-read
            # the registry after every await on this path; a run still in
            # flight is not evidence yet (it may still fail), so defer —
            # without skipping the timeout backstop below.
            if await self._fail_if_final_run_failed(node):
                continue
            if self._check_run_in_flight(node):
                worker_has_run = False
            if node.awaiting_check_at is None and worker_has_run:
                established_at = datetime.now(UTC)
                await self._store.update_node(
                    node.id, awaiting_check_at=established_at,
                )
                node.awaiting_check_at = established_at

            # Check timeout. Runs UNCONDITIONALLY — regardless of worker
            # evidence — because it is the only backstop while evidence is
            # absent (see the "no worker evidence" branch below, which
            # skips everything past this point). ref_time falls back to
            # started_at while awaiting_check_at is still None: a worker
            # that never runs still fails on the overall deadline measured
            # from node start, so this can't hang. F087's wall-clock
            # reaper does NOT cover awaiting_check nodes (only
            # status='running'), so this fallback is the ONLY bound on
            # that phase — started_at is guaranteed non-NULL here since
            # _launch_check_node always sets it before a node can reach
            # awaiting_check.
            ref_time = node.awaiting_check_at or node.started_at
            if ref_time:
                if ref_time.tzinfo is None:
                    ref_time = ref_time.replace(tzinfo=UTC)
                elapsed_total = (datetime.now(UTC) - ref_time).total_seconds()
                effective_timeout = self._effective_timeout(node)
                if elapsed_total > effective_timeout:
                    await self._finalize_awaiting_check_node(
                        node,
                        status="failed",
                        error=f"Completion check timed out after {effective_timeout}s ({node.check_attempts} attempts)",
                    )
                    continue

            # codex P1 round 5 (FINDING G): the completion check is
            # MEANINGLESS until the worker has run — do not consult it at
            # all. Before this fix, only the success branch gated on
            # worker evidence; the failure branch had no gate whatsoever,
            # so a `test -f /tmp/done.flag`-shaped check (the CORRECT
            # shape — false before the work, true after) exited 1 before
            # the worker had even launched and was accepted as DEFINITIVE
            # FAILURE: the node was killed and its worker disabled for a
            # condition that was about to become true. (The `pgrep -f ...
            # || exit 0` pattern FINDING A defended against is, in
            # hindsight, a BAD completion check — true both before and
            # after the work — so hardening against it broke the good
            # pattern.) Skipping here — before running the shell command
            # at all — also means no subprocess is spawned for a poll that
            # cannot produce a meaningful answer, and check_attempts is
            # not consumed by it (max_check_attempts is a termination
            # condition; pre-fix, EVERY branch — including the success
            # branch's own defer path — incremented check_attempts on
            # these invalid polls, so a check could exhaust its attempt
            # budget purely from polls that ran before the worker had a
            # chance to do anything).
            if not worker_has_run:
                continue

            # Check interval throttle. Only relevant once we're actually
            # about to run the shell command (worker evidence exists).
            if node.completion_check_interval and node.last_check_at:
                last = node.last_check_at
                if last.tzinfo is None:
                    last = last.replace(tzinfo=UTC)
                elapsed = (datetime.now(UTC) - last).total_seconds()
                if elapsed < node.completion_check_interval:
                    continue

            # Check max attempts
            if node.max_check_attempts and node.check_attempts >= node.max_check_attempts:
                await self._finalize_awaiting_check_node(
                    node,
                    status="failed",
                    error=f"Completion check exceeded max attempts ({node.max_check_attempts})",
                )
                continue

            # Run the completion check
            try:
                check = await (
                    self._run_completion_check(node, lineage_internal=True)
                    if internal
                    else self._run_completion_check(node)
                )
                attempts = (node.check_attempts or 0) + 1
                now = datetime.now(UTC)

                result = None
                if check.status == "success":
                    result = await self._read_node_result(node, dag)
                # codex P1 (PR #656 round 6): the shell command and result
                # read are awaited too, so the worker's final run can start,
                # disable itself and fail meanwhile. Re-read after the last
                # await, before accepting a result.
                if await self._fail_if_final_run_failed(
                    node, check_attempts=attempts, last_check_at=now,
                ):
                    continue
                # codex P1 (PR #656 round 7): a run in flight may still be
                # doing the work that changes the completion state, so no
                # shell outcome -- pass OR fail -- is terminal until it ends.
                if check.status != "pending" and self._check_run_in_flight(node):
                    check = CheckResult(status="pending", detail=check.detail)

                if check.status == "success":
                    # worker_has_run was established above; the in-flight
                    # and retained-failure re-reads just before this branch
                    # cover every await since then.
                    # Terminal transition + heartbeat cancel both go through
                    # _finalize_awaiting_check_node — see its docstring for
                    # why cleanup lives there and not inline per-branch.
                    await self._finalize_awaiting_check_node(
                        node,
                        status="completed",
                        result=result,
                        check_attempts=attempts,
                        last_check_at=now,
                    )
                    logger.info(
                        "Completion check passed for node %s (attempt %d)",
                        node.name, attempts,
                    )
                elif check.status == "failed":
                    error_msg = f"Completion check failed: {check.detail}" if check.detail else "Completion check failed (exit code 1)"
                    await self._finalize_awaiting_check_node(
                        node,
                        status="failed",
                        error=error_msg,
                        check_attempts=attempts,
                        last_check_at=now,
                    )
                    logger.warning(
                        "Completion check definitively failed for node %s (attempt %d): %s",
                        node.name, attempts, check.detail,
                    )
                else:
                    await self._store.update_node(
                        node.id, check_attempts=attempts, last_check_at=now,
                    )
                    node.check_attempts = attempts
                    node.last_check_at = now
                    logger.debug(
                        "Completion check pending for node %s (attempt %d)",
                        node.name, attempts,
                    )
            except Exception:
                logger.exception(
                    "Error polling completion check for node %s", node.name
                )

    def _check_run_in_flight(self, node: DAGNode) -> bool:
        """Whether node's heartbeat check has a run executing right now."""
        registry = getattr(self._dynamic_loader, "_registry", None)
        return _registry_run_in_flight(registry, node.check_name)

    def _release_check(self, node: DAGNode) -> None:
        """Drop the registry's per-name state for a node that is now terminal.

        #668: launch protects a check's retained failure from eviction until
        its node consumes it, which a terminal node never will, so each
        terminal write of a check node calls this (_sync_check_node and
        _abandon_check release inline). A failure that the disable's cancelled
        run records later lands unprotected, under the registry's cap. No-op
        for non-check nodes.
        """
        registry = getattr(self._dynamic_loader, "_registry", None)
        _registry_consume_disabled_run_failure(registry, node.check_name)

    async def _fail_if_final_run_failed(self, node: DAGNode, **fields: Any) -> bool:
        """Fail an awaiting_check node whose self-disabling final run failed.

        codex P1 (PR #656 round 5/6): enabled=False in the DB counts as
        worker evidence, so a retained final-run failure must win over it.
        The registry is live state, so callers re-read it after every await
        in _poll_awaiting_checks rather than trusting an earlier answer.
        Returns True if the node was failed.
        """
        registry = getattr(self._dynamic_loader, "_registry", None)
        if not _registry_final_run_failed(registry, node.check_name):
            return False
        await self._finalize_awaiting_check_node(
            node,
            status="failed",
            error="Check disabled itself but its final run failed",
            **fields,
        )
        # Consumed only after the failure is persisted.
        _registry_consume_disabled_run_failure(registry, node.check_name)
        return True

    async def _heartbeat_worker_has_run(self, node: DAGNode) -> bool:
        """Whether node's heartbeat check has completed at least one
        SUCCESSFUL run.

        codex P1 round 3: originally gated acceptance of a passing shell
        completion_check only. codex P1 round 5 (FINDING G) broadened the
        call site: the completion check is meaningless in EITHER direction
        (pass or fail) until the worker has run, so _poll_awaiting_checks
        now gates whether the shell command is even executed on this
        single evidence check, computed once per poll and reused — not
        three independent per-branch gates that must each be remembered
        (which is how the failure branch was missed in the first place).
        See the call site for the full reasoning.

        Durable evidence only: DynamicCheckLoader.get_successful_run_count
        (run_count - error_count) > 0. Two proxies used in the previous
        round of this fix are deliberately NOT used anymore:
        - raw run_count > 0: counts ATTEMPTS, not successes —
          update_run_stats() increments it on failed/timed-out runs
          too, so a check whose first LLM turn errored would satisfy
          the gate despite never doing real work.
        - registry absence / check.active == False as independent
          "self-disabled, therefore ran" evidence: this conflated
          "genuinely self-disabled after succeeding" (already covered
          by the successful-run counter below — a self-disable only
          ever reaches the DB via check.run() returning normally,
          which update_run_stats() then records as a success) with
          "never registered at all" (a cold restart, or a
          DynamicCheckLoader.sync() that hasn't run yet, leaves the
          registry empty for a check that has never executed once).

        On the self-disable ordering race (manage_check(action=
        "disable") unregisters the check synchronously DURING
        check.run(), while update_run_stats() only commits AFTER
        check.run() returns): dropping registry-absence means this now
        just defers acceptance by one poll cycle rather than
        reintroducing the deadlock. update_run_stats(success=True) is
        the very next awaited statement after check.run() returns
        without raising, in both call sites that invoke it
        (HeartbeatRunner._tick and .trigger_check) — and the
        awaiting_check wall-clock timeout is unconditional regardless
        (see _finalize_awaiting_check_node), so there is no path back
        to an unbounded wedge even in the rare case where the same
        turn errors or times out after disabling (that nets zero
        successful runs and resolves via timeout — the correct
        outcome for "worker run reports failure", not silent success).

        codex P2 round 4: that update_run_stats(success=True) call is
        itself wrapped in a bare try/except that logs a WARNING and
        SWALLOWS (runner.py) — and by the time it runs, disable has
        already unregistered the check. A genuine self-disable whose
        stats write then fails leaves the successful-run counter at
        zero with no worker left to ever correct it, wedging the node
        until wall-clock timeout: a false TIMEOUT instead of the false
        SUCCESS this fix wave started out closing, just a rarer
        trigger. When the counter reads zero, fall back to
        DynamicCheckLoader.is_check_disabled: manage_check(action=
        "disable") commits enabled=False BEFORE unregistering, so that
        row is durable proof the check ran and chose to stop,
        independent of whether the stats write that followed it
        landed. See is_check_disabled's docstring for why this is NOT
        a reintroduction of the registry-absence signal dropped above.

        Trade-off, stated plainly: this also accepts a check that a
        human or another agent disabled BEFORE it ever ran once. That
        is deliberate. Once a check is durably off, nothing will ever
        confirm the work through it again, so continuing to defer has
        no safety benefit — and a check node with no completion_check
        at all has always trusted bare disable alone as sufficient
        (see _sync_check_node), predating this entire fix wave. The
        shell completion_check remains the actual ground truth being
        trusted either way.

        Fails CLOSED (returns False, deferring completion to the next
        poll) on a lookup error — the alternative, failing open, would
        reintroduce exactly the false-success risk this gate exists to
        close, just behind a rarer trigger.

        KNOWN RESIDUAL (codex P2 round 6, FINDING H) — accepted, not
        fixed here. A successful run whose update_run_stats(success=True)
        write fails (runner.py:237-243 swallows it), with no self-disable,
        is invisible to this gate: the successful-run counter stays 0,
        is_check_disabled stays False, and this method keeps returning
        False until either a LATER run's write succeeds or the node hits
        its wall-clock deadline. Accepted because the failure mode is the
        one this whole fix wave prefers: a false TIMEOUT (status="failed",
        an explicit error, retry_node-recoverable) rather than a false
        SUCCESS (silent, permanent, poisons every downstream node).
        Accepted also because the precondition is narrow, not the common
        case: it needs a node timeout BELOW the heartbeat's own scheduling
        cadence — _launch_check_node hardcodes interval_seconds=300
        (orchestrator.py:2494) while dag_node_default_timeout is 600
        (config.py:1040) — stacked on an independently rare DB write
        failure. Root cause is the swallow in runner.py, which corrupts
        stats for every check type, not just DAG-managed ones (F034.3's
        self-tuning reads the same counters), and is tracked separately as
        issue #590.

        Evidence-signal history, so this isn't re-litigated: registry
        presence/absence and raw run_count were both tried and rejected
        (round 3) — attempts ≠ successes, and absence ≠ "ran". run_count -
        error_count plus enabled=False (round 4) is what survived: both
        are committed DB facts, each written by exactly one code path. An
        in-process consecutive_failures==0 signal was considered (round 6)
        and rejected — it IS success-specific, unlike raw run_count, but
        it's a rolling counter: the next unrelated run failing silently
        erases the evidence it exists to preserve, so it would work in
        testing and evaporate in production.
        """
        if not node.check_name or not self._dynamic_loader:
            # No heartbeat check to gate on — nothing to defer for.
            return True
        try:
            successful_runs = await self._dynamic_loader.get_successful_run_count(
                node.check_name
            )
        except Exception:
            logger.debug(
                "Could not read successful run count for check %s — deferring node %s",
                node.check_name, node.name,
            )
            return False
        if successful_runs:
            return True
        # codex P1 (PR #656): enabled=False commits DURING the run that
        # disables itself, so it proves the run finished only once that run
        # is no longer in flight.
        registry = getattr(self._dynamic_loader, "_registry", None)
        if registry is not None and _registry_run_in_flight(registry, node.check_name):
            return False
        try:
            disabled = await self._dynamic_loader.is_check_disabled(node.check_name)
        except Exception:
            logger.debug(
                "Could not read disabled state for check %s — deferring node %s",
                node.check_name, node.name,
            )
            return False
        return bool(disabled)

    async def _finalize_awaiting_check_node(
        self,
        node: DAGNode,
        *,
        status: str,
        error: str | None = None,
        result: dict | None = None,
        check_attempts: int | None = None,
        last_check_at: datetime | None = None,
    ) -> None:
        """Single choke point for every terminal transition out of
        awaiting_check: persist the status, then cancel the heartbeat check.

        codex P2: the timeout and max_check_attempts branches used to
        persist status="failed" and `continue` straight past cleanup —
        the dynamic check stayed registered, and with urgent=True (which
        exempts it from quiet-hour suppression too) kept burning LLM
        turns on a DAG that had already failed. Success and definitive
        failure already called _cancel_heartbeat_check inline; a fourth
        near-identical call site was exactly how the other two got
        skipped in the first place. Routing all four through one method
        makes the cancel structural — attached to reaching a terminal
        status — rather than something each branch has to remember to
        add. (The one other awaiting_check exit, the "no valid check
        command" branch above, isn't routed through this: a node only
        reaches awaiting_check when completion_check is a non-empty
        string, so that branch is unreachable in practice.)
        """
        # codex P1 (PR #656 round 8): callers decide the terminal status
        # after their last in-flight read, but the check stays registered
        # until _cancel_heartbeat_check below — a run could start during the
        # awaited update and do work after the node was decided. Fence new
        # runs before the first await; the disable unregisters (and so
        # unfences) the check. If the status write fails the node is not
        # terminal, so its worker must be able to run again.
        #
        # codex P1 (PR #656 round 10): a disable→enable cycle during the
        # terminal write dropped the fence (unregister) and failed to
        # re-apply it (register saw a fresh name). begin_finalization +
        # end_finalization keep the fence independent of registration state
        # so the check stays fenced until finalization completes.
        registry = getattr(self._dynamic_loader, "_registry", None)
        begin_finalization = (
            getattr(registry, "begin_finalization", None)
            if node.check_name else None
        )
        end_finalization = (
            getattr(registry, "end_finalization", None)
            if node.check_name else None
        )
        if callable(begin_finalization):
            begin_finalization(node.check_name)
        completed_at = datetime.now(UTC)
        update_kwargs: dict[str, object] = {"status": status, "completed_at": completed_at}
        if error is not None:
            update_kwargs["error"] = error
        if result is not None:
            update_kwargs["result"] = result
        if check_attempts is not None:
            update_kwargs["check_attempts"] = check_attempts
        if last_check_at is not None:
            update_kwargs["last_check_at"] = last_check_at

        try:
            await self._store.update_node(node.id, **update_kwargs)
        except BaseException:
            if callable(end_finalization):
                end_finalization(node.check_name)
            raise
        node.status = status
        node.completed_at = completed_at
        if error is not None:
            # Later steps of this tick read the in-memory node: the fix stage
            # decides on parent.error, and its retry archives this attempt.
            node.error = error
        if result is not None:
            node.result = result
        if check_attempts is not None:
            node.check_attempts = check_attempts
        if last_check_at is not None:
            node.last_check_at = last_check_at

        # The node is terminal from here on, so its cleanup must survive a
        # cancel during the disable (#668): a stale fence would block the
        # worker of a retry, which re-registers the same check name. A disable
        # interrupted this way is retried by _sweep_leaked_heartbeat_checks.
        try:
            await self._cancel_heartbeat_check(node)
        finally:
            self._release_check(node)
            # Unfence after the disable so a re-enable that raced in stays
            # fenced until now; a check re-enabled after this point is fine.
            if callable(end_finalization):
                end_finalization(node.check_name)

    async def _cancel_heartbeat_check(self, node: DAGNode) -> None:
        """Disable the heartbeat check for a node that resolved via shell completion_check.

        Best-effort: errors are logged at DEBUG and swallowed so a transient
        failure never prevents the node from reaching its terminal status.
        """
        if not node.check_name or not self._dynamic_loader:
            return
        try:
            await self._dynamic_loader.manage_check(
                action="disable", name=node.check_name
            )
        except Exception:
            logger.debug(
                "Could not disable heartbeat check %s after node %s resolved",
                node.check_name, node.name,
            )

    async def _run_completion_check(self, node: DAGNode, *, lineage_internal: bool = False) -> CheckResult:
        """Run a completion_check shell command.

        ``lineage_internal``: the node's DAG is internal_only. Its command must
        then be exactly the built-in PR check, which runs as argv with no shell
        and a from-scratch environment; any other command raises
        LineageShellCheckRefused and nothing is started (the poll refuses such
        a node first, so this is the last line, at the only spawn site).

        Exit code semantics:
            0 → success (done)
            1 → failed (definitively)
            2 → pending (still running, keep polling)
        Any other exit code or error is treated as pending.

        F064.3: subprocess runs with `cwd=workspace_path` so a relative
        path inside the check command resolves under the node's workspace
        rather than the orchestrator process's cwd. The workspace dir is
        ensured to exist (mkdir parents) before the subprocess launch so
        ``create_subprocess_shell`` doesn't FileNotFoundError on a fresh
        node. Containment is asserted unconditionally as a security boundary.
        """
        cmd = node.completion_check
        if not cmd:
            return CheckResult("success")
        if lineage_internal and lineage_refuses_check(cmd):
            raise LineageShellCheckRefused(lineage_shell_check_message([node.name]))

        # F064.3: derive the per-node workspace + assert containment. The
        # dag attribute isn't on the node directly; we read it from the
        # parent DAG row via the FK. The completion-check subprocess MUST
        # run with cwd inside the workspace root — if we can't derive a
        # safe workspace, FAIL the check rather than fall through to
        # cwd=None (which would run in the orchestrator process's working
        # directory and defeat the security boundary).
        # @codex P2 on 37fc50f: previously this branch logged+fell through
        # to cwd=None, which is the exact behavior the containment check
        # is meant to prevent.
        cwd_arg: str
        try:
            dag = await self._store.get_dag(node.dag_id)
            if dag is None:
                return CheckResult(
                    "failed",
                    f"workspace setup failed: DAG {node.dag_id} not found",
                )
            root = self._settings.dag_workspace_root
            workspace = compute_workspace_path(dag.id, node.name, root)
            assert_inside_root(workspace, root)
            workspace.mkdir(parents=True, exist_ok=True)
            cwd_arg = str(workspace)
            # The built-in PR check (nous/dag/typed_checks.py) ignores PRs opened before the DAG, so a branch name
            # reused from an older PR cannot settle the node before this DAG's PR exists.
            nous_env: dict[str, str] = {}
            # Its --job-file names a launched job's id file, read with the job's status under the workspace.
            workspace_dir = getattr(self._settings, "workspace_dir", None)
            if workspace_dir:
                nous_env["NOUS_WORKSPACE_DIR"] = str(workspace_dir)
            dag_created_at = getattr(dag, "created_at", None)
            if dag_created_at is not None:
                nous_env["NOUS_DAG_CREATED_AT"] = dag_created_at.isoformat()
            if lineage_internal:
                check_env = {"PATH": os.environ.get("PATH", os.defpath)}
                check_env.update({k: os.environ[k] for k in _TYPED_CHECK_ENV_PASSTHROUGH if k in os.environ})
                if self._settings.github_token:
                    check_env["GITHUB_TOKEN"] = self._settings.github_token
                check_env.update(nous_env)
            else:
                check_env = {**agent_command_env(), **nous_env}
        except (ValueError, OSError) as e:
            logger.warning(
                "F064.3: completion_check workspace setup failed for node %s — %s; "
                "failing the check (refusing to run with unsafe cwd)",
                node.name, e,
            )
            return CheckResult(
                "failed",
                f"workspace containment failure: {e}",
            )

        try:
            if lineage_internal:
                # The built-in PR check, exactly (lineage_refuses_check): every
                # argument's charset excludes whitespace, so splitting on the
                # single spaces gives its argv. This interpreter, not PATH's,
                # and -P -s: neither the node's directory nor the user's own
                # site folder is on sys.path, so no file there can stand in
                # for a module.
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-P",
                    "-s",
                    *cmd.strip().split(" ")[1:],
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd_arg,
                    stdin=asyncio.subprocess.DEVNULL if command_user() is not None else None,
                    **command_start(check_env),
                    start_new_session=True,
                )
            else:
                proc = await asyncio.create_subprocess_shell(
                    cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd_arg,
                    stdin=asyncio.subprocess.DEVNULL if command_user() is not None else None,
                    **command_start(check_env),
                    # Own process group, so that a timeout stops the whole
                    # command and not only the /bin/sh that started it.
                    start_new_session=True,
                )
            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=_CHECK_CMD_TIMEOUT,
                )
            except asyncio.TimeoutError:
                # even_if_exited: a job that outlived the check's shell and is
                # still in its process group is stopped as well, or every
                # timed-out poll would leave one more process and two more
                # open pipes behind.
                await kill_process_group(proc, even_if_exited=True)
                logger.warning(
                    "Completion check command timed out (%.0fs) for node %s",
                    _CHECK_CMD_TIMEOUT, node.name,
                )
                return CheckResult("pending", "command timed out")
            except asyncio.CancelledError:
                # The tick was cancelled mid-check (shutdown): the command
                # must not outlive it.
                await kill_process_group(proc, even_if_exited=True)
                raise

            if proc.returncode == 0:
                return CheckResult("success")
            elif proc.returncode == 1:
                detail = (stderr or b"").decode(errors="replace").strip()
                return CheckResult("failed", detail or "exit code 1")
            else:
                # Exit code 2 or anything else → still pending
                return CheckResult("pending")
        except Exception as e:
            logger.error("Completion check error for node %s: %s", node.name, e)
            return CheckResult("pending", str(e))

    def _effective_timeout(self, node: DAGNode) -> int:
        """Clamp node.timeout_seconds to settings.dag_node_max_timeout.

        Defensive re-clamp: store already clamps at insert, but historical rows
        or direct DB writes may carry values above the current ceiling.
        """
        return min(node.timeout_seconds, self._settings.dag_node_max_timeout)

    def _effective_stall_timeout(self, node: DAGNode) -> int | None:
        """F064.1: resolve per-node stall timeout, applying defaults/clamps.

        Returns None when stall detection should be skipped for this node.

        Cascade semantics (matches DAGNodeSpec description):
        - per-node `stall_timeout_seconds` is None  → fall back to the operator
          default `NOUS_DAG_NODE_DEFAULT_STALL_TIMEOUT`. Setting the default to
          0 globally disables for unset rows; this is how operators opt out of
          stall detection for pre-existing data without touching the DAGNodeSpec
          field. (Per @codex P1 on 9ee630a: docs+code were inconsistent — the
          spec field description previously said "None disables" which was
          wrong; corrected on DAGNodeSpec to read "None = use global default".)
        - per-node `stall_timeout_seconds` is 0     → explicitly disabled
          PER NODE, regardless of the global default. Mirrors Symphony §8.5
          semantics for `stall_timeout_ms <= 0`.
        - otherwise clamp to settings.dag_node_max_stall_timeout.
        """
        per_node = node.stall_timeout_seconds
        if per_node is None:
            default = self._settings.dag_node_default_stall_timeout
            return default if default > 0 else None
        if per_node == 0:
            return None
        return min(per_node, self._settings.dag_node_max_stall_timeout)

    async def _reap_overrun_nodes(self, dag: ExecutionDAG) -> None:
        """F087: fail running nodes that blew past their wall-clock budget.

        Timeout enforcement is otherwise delegated entirely to the underlying
        primitive: `_launch_subtask_node` hands `_effective_timeout(node)` to
        the subtask and the DAG node itself never checks elapsed time. That
        holds while the subtask is alive, but a subtask orphaned by a crash
        (`reclaim_stale` runs once at worker start and only touches rows
        already past timeout) leaves the node 'running' forever — which keeps
        its DAG 'running' forever and permanently consumes one of the
        MAX_ACTIVE_DAGS slots. Five of those and dag_create is bricked.

        The grace period exists so this never preempts the primitive's own,
        richer error: the subtask executor gets `timeout` seconds to fail the
        node itself, and only if it is still 'running' `grace` seconds later
        do we conclude nobody is coming.

        Mirrors F064.1's ordering: tear the primitive down BEFORE marking the
        node failed, so a still-live subtask stops burning tokens and holding
        a worker slot rather than running on untracked.
        """
        now = datetime.now(UTC)
        grace = self._settings.dag_node_timeout_grace_seconds
        for node in dag.nodes:
            if node.status != "running":
                # @codex P2 on a616310: clear the cancel-confirmation counter
                # for any node that is no longer running. Without this, a node
                # that settled normally (via _sync_subtask_node) after a failed
                # cancellation kept its count, and a LATER retry — which reuses
                # the same node id — inherited it, hitting the cap early and
                # abandoning a live replacement worker. Covers both settling
                # and being reset to 'pending' by a retry, since the reaper
                # runs before dispatch in the tick.
                self._reap_defer_counts.pop(node.id, None)
                continue
            started = node.started_at
            if started is None:
                # Launched without a timestamp — wall-clock is unknowable, so
                # leave it to stall detection rather than guess.
                continue
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            budget = self._effective_timeout(node) + grace
            elapsed = (now - started).total_seconds()
            if elapsed <= budget:
                continue

            # node.started_at is set at DISPATCH, but a subtask sits 'pending'
            # until a worker dequeues it. With NOUS_SUBTASK_WORKERS=2 and a
            # five-deep pending queue, a legitimate task can wait past
            # timeout+grace before running a single turn.
            #
            # The dispatch clock is therefore only an upper bound on real
            # execution time — useful as a cheap pre-filter (subtask.started_at
            # is always >= node.started_at, so a node inside budget by the
            # dispatch clock is certainly inside it by the execution clock),
            # but never as the decision.
            #
            # @codex P2 on 2ccc026 spared 'pending' subtasks; @codex P2 on
            # 7cc6ae0 caught that this was a half-measure — the moment a worker
            # dequeues a long-queued task its status flips to 'running' while
            # node.started_at still holds the dispatch time, so the very next
            # tick reaped work that had just begun. Measure from the execution
            # clock instead of adding another status guard.
            if node.node_type in _SUBTASK_BACKED and node.subtask_id and self._subtask_mgr:
                try:
                    subtask = await self._subtask_mgr.get(node.subtask_id)
                except Exception:
                    # @codex P2 on ab0ff44: swallowing this to `None` fell
                    # through and reaped on the DISPATCH clock — re-creating
                    # the exact false positive the execution-clock check
                    # exists to prevent, on nothing worse than a transient DB
                    # blip. Reaping is destructive and this backstop is never
                    # urgent to the second, so defer to the next tick instead
                    # of deciding from a clock we know is wrong.
                    logger.warning(
                        "F087: could not read the execution clock for node %s "
                        "— deferring the reap rather than deciding from the "
                        "dispatch clock",
                        node.name, exc_info=True,
                    )
                    continue
                if subtask is not None:
                    if subtask.status == "pending":
                        logger.debug(
                            "F087: node %s is past its dispatch-clock budget "
                            "but its subtask is still queued — not reaping",
                            node.name,
                        )
                        continue
                    exec_started = getattr(subtask, "started_at", None)
                    if exec_started is not None:
                        if exec_started.tzinfo is None:
                            exec_started = exec_started.replace(tzinfo=UTC)
                        exec_elapsed = (now - exec_started).total_seconds()
                        if exec_elapsed <= budget:
                            logger.debug(
                                "F087: node %s is past its dispatch-clock "
                                "budget but has only been executing %.0fs — "
                                "not reaping",
                                node.name, exec_elapsed,
                            )
                            continue
                        elapsed = exec_elapsed

            error_msg = (
                f"exceeded wall-clock budget: running {elapsed:.0f}s "
                f"(timeout {self._effective_timeout(node)}s + grace {grace}s)"
            )
            logger.warning(
                "F087: reaping node %s (dag %s) — %s",
                node.name, dag.id, error_msg,
            )
            await self._cancel_node(node)

            # @codex P2 on ac9da7f: the subtask can complete between the status
            # read above and this cancel. SubtaskManager.cancel refuses to
            # touch an already-terminal row, so in that window the work
            # actually SUCCEEDED and its result is persisted — overwriting the
            # node as failed would discard a real result and could fail the
            # whole DAG on a technicality. Terminal nodes are no longer
            # re-synced, so this is the last chance to notice. Re-read and
            # hand it to the normal completion path instead.
            #
            # @codex P2 on ab0ff44: this must cover a concurrent FAILURE too,
            # not just a completion. A subtask that goes running -> failed in
            # the same window is equally terminal, cancel() equally declines to
            # touch it, and falling through replaced its real error with the
            # generic wall-clock message — losing the actual reason permanently,
            # since terminal nodes are never re-synced. The distinction that
            # matters is WHO ended it: a row that reached completed/failed on
            # its own carries the truth, whereas 'cancelled' is the reaper's own
            # doing and the wall-clock error is the honest description there.
            if node.node_type in _SUBTASK_BACKED and node.subtask_id and self._subtask_mgr:
                try:
                    settled = await self._subtask_mgr.get(node.subtask_id)
                except Exception:
                    # @codex P2 on e033668: converting this to `settled = None`
                    # treated a FAILED READ as proof that the reaper won, and
                    # overwrote the primitive's real terminal outcome with the
                    # generic wall-clock error. Sibling of the pre-cancel
                    # lookup fixed in the previous commit — same swallow, same
                    # destructive fall-through, and I fixed only one of the two
                    # while touching both. Defer instead: the subtask is
                    # already cancelled, so the next tick either syncs its
                    # persisted outcome or reaps it once the read succeeds.
                    logger.warning(
                        "F087: could not confirm node %s's outcome after "
                        "cancelling — deferring rather than assuming the reap "
                        "won",
                        node.name, exc_info=True,
                    )
                    continue
                if settled is not None and settled.status in ("completed", "failed"):
                    logger.info(
                        "F087: node %s reached '%s' on its own while being "
                        "reaped — keeping the primitive's own outcome instead "
                        "of the wall-clock error",
                        node.name, settled.status,
                    )
                    self._reap_defer_counts.pop(node.id, None)
                    await self._sync_subtask_node(node, dag)
                    continue

                # @codex P2 on f409568: `_cancel_node` swallows its errors, so
                # a confirmation read of 'running'/'pending' means cancellation
                # did NOT take. Marking the node failed here would abandon a
                # worker that is still executing, and terminal nodes are never
                # re-synced, so its eventual result would be discarded.
                #
                # Bounded, because unbounded deferral would re-create the wedge
                # the reaper exists to prevent: an orphaned row whose worker
                # died stays 'running' forever and would never be reaped. After
                # the cap we fail it anyway, saying so explicitly rather than
                # claiming a clean timeout.
                if settled is not None and settled.status in ("running", "pending"):
                    tries = self._reap_defer_counts.get(node.id, 0) + 1
                    self._reap_defer_counts[node.id] = tries
                    if tries < _MAX_REAP_CANCEL_RETRIES:
                        logger.warning(
                            "F087: cancellation of node %s did not take (still "
                            "%s) — deferring the reap (%d/%d) rather than "
                            "abandoning a live worker",
                            node.name, settled.status, tries,
                            _MAX_REAP_CANCEL_RETRIES,
                        )
                        continue
                    self._reap_defer_counts.pop(node.id, None)
                    error_msg = (
                        f"{error_msg}; cancellation could not be confirmed "
                        f"after {tries} attempts (subtask still "
                        f"'{settled.status}' — it may still be running)"
                    )
                else:
                    self._reap_defer_counts.pop(node.id, None)

            # @codex P2 on a616310: the confirmation above was subtask-only.
            # For a check node, `_cancel_node` calls manage_check(disable) and
            # swallows any error — so a transient failure left the dynamic
            # check enabled and registered while the DAG node was marked
            # failed, and terminal nodes are never re-synced, so the check kept
            # running indefinitely. Same bounded deferral, same reasoning.
            elif node.node_type == "check" and node.check_name and self._dynamic_loader:
                registry = getattr(self._dynamic_loader, "_registry", None)
                still = registry.get_check(node.check_name) if registry else None
                if still is not None and getattr(still, "active", False):
                    tries = self._reap_defer_counts.get(node.id, 0) + 1
                    self._reap_defer_counts[node.id] = tries
                    if tries < _MAX_REAP_CANCEL_RETRIES:
                        logger.warning(
                            "F087: check '%s' for node %s is still active after "
                            "disable — deferring the reap (%d/%d) rather than "
                            "leaving it running untracked",
                            node.check_name, node.name, tries,
                            _MAX_REAP_CANCEL_RETRIES,
                        )
                        continue
                    self._reap_defer_counts.pop(node.id, None)
                    error_msg = (
                        f"{error_msg}; the dynamic check could not be disabled "
                        f"after {tries} attempts (it may still be running)"
                    )
                else:
                    self._reap_defer_counts.pop(node.id, None)

            await self._store.update_node(
                node.id,
                status="failed",
                error=error_msg,
                completed_at=now,
            )
            node.status = "failed"
            node.error = error_msg
            node.completed_at = now
            self._release_check(node)

    async def _check_stalled_nodes(self, dag: ExecutionDAG) -> None:
        """F064.1: mark running nodes failed when no activity ping arrived in time.

        Policy (plan §4.3):
        - Only inspects status='running' nodes (sync already moved completed ones)
        - NULL last_activity_at → NOT flagged (wall-clock is the fallback). This
          covers (a) brand-new nodes between launch and first ping and (b) the
          legitimate case where all three ping sites failed silently.
        - Cascade is left to the existing _propagate_failures call later in the
          same tick — we just flip status to failed here.
        """
        now = datetime.now(UTC)
        for node in dag.nodes:
            if node.status != "running":
                continue
            stall = self._effective_stall_timeout(node)
            if stall is None:
                continue
            last = node.last_activity_at
            if last is None:
                # No ping yet — treat as not-stalled. Wall-clock timeout is
                # the fallback. See plan §4.3 NULL-fallback policy.
                continue
            if last.tzinfo is None:
                last = last.replace(tzinfo=UTC)
            elapsed = (now - last).total_seconds()
            if elapsed > stall:
                error_msg = f"stalled: no activity for {elapsed:.0f}s (limit {stall}s)"
                logger.warning(
                    "F064.1: marking node %s (dag %s) failed — %s",
                    node.name, dag.id, error_msg,
                )
                # @codex P1 on 9ee630a: tear down the underlying primitive
                # BEFORE marking the node failed. Without this, the subtask
                # keeps running (consuming tokens, holding worker slots) and
                # is no longer tracked by _sync_node_statuses (which only
                # processes nodes still marked 'running'). _cancel_node is
                # exception-safe — its own try/except absorbs "couldn't
                # cancel" cases so stall handling never blocks on cleanup.
                await self._cancel_node(node)
                await self._store.update_node(
                    node.id,
                    status="failed",
                    error=error_msg,
                    completed_at=now,
                )
                node.status = "failed"
                node.error = error_msg
                node.completed_at = now
                self._release_check(node)

    async def _read_node_result(self, node: DAGNode, dag: ExecutionDAG) -> str | None:
        """Read result from status file convention, fall back to node's existing result. A file that is there and
        cannot be used is named in the result, with the reason, before the node's own.

        F064.3: routes through compute_workspace_path (lenient transformation
        of legacy unsafe node names → safe path equivalents) and asserts
        containment under the configured workspace root UNCONDITIONALLY,
        regardless of dag_workspace_safety_enabled. Path traversal is a
        security boundary, not a feature — even pre-flag rows must not
        escape the root via symlink or naive ``..``.
        """
        root = self._settings.dag_workspace_root
        try:
            status_dir = compute_workspace_path(dag.id, node.name, root)
        except ValueError as e:
            logger.warning(
                "F064.3: refusing to read result for node %s in DAG %s — %s",
                node.name, dag.id, e,
            )
            return node.result
        result_file = status_dir / "result"
        try:
            assert_inside_root(status_dir, root)
            if not os.path.lexists(result_file):
                return node.result
            if result_file.is_symlink():  # for the reason; the open below follows no link
                raise PathRefused("it is a link")
            data = _read_bytes(root, result_file, _RESULT_MAX_BYTES)
            if len(data) > _RESULT_MAX_BYTES:
                raise PathRefused(f"it is over {_RESULT_MAX_BYTES:,} bytes")
        except (OSError, ValueError) as e:
            logger.warning("Result file of node %s in DAG %s not read: %s", node.name, dag.id, e)
            why = e if isinstance(e, PathRefused) else "it cannot be read"
            note = f"The result file of this step was not read: {why}."
            return f"{note}\n\n{node.result}" if node.result else note
        return data.decode("utf-8", "replace").strip() or node.result

    async def _propagate_failures(self, dag: ExecutionDAG) -> None:
        """Transitively block/cancel nodes whose predecessors have failed."""
        # Build separate maps for dependency and cancel_cascade edges
        dep_map: dict[str, set[str]] = {str(n.id): set() for n in dag.nodes}
        cancel_map: dict[str, set[str]] = {str(n.id): set() for n in dag.nodes}
        node_by_id: dict[str, DAGNode] = {str(n.id): n for n in dag.nodes}

        for edge in dag.edges:
            if edge.edge_type in PREDECESSOR_EDGE_TYPES:
                dep_map[str(edge.to_node_id)].add(str(edge.from_node_id))
            elif edge.edge_type == "cancel_cascade":
                cancel_map[str(edge.to_node_id)].add(str(edge.from_node_id))

        # Find all failed node IDs
        failed_ids: set[str] = set()
        for node in dag.nodes:
            if node.status == "failed":
                failed_ids.add(str(node.id))

        if not failed_ids:
            return

        # Find nodes to cancel (cancel_cascade edges — direct only)
        to_cancel: set[str] = set()
        for node_id, predecessors in cancel_map.items():
            node = node_by_id[node_id]
            if node.status in _TERMINAL:
                continue
            if predecessors & failed_ids:
                to_cancel.add(node_id)

        # Apply cancelled status (cancel_cascade targets) FIRST — conditional
        # (Harness Phase 3 §3.3). Only a cancel that WON poisons its
        # dependents: a target that finished between the tick's load and this
        # write keeps its outcome, and its dependents must not be blocked for a
        # cancellation that never happened.
        cancelled: set[str] = set()
        for node_id in to_cancel:
            if await self._cancel_one(node_by_id[node_id], "Cancelled by predecessor failure"):
                cancelled.add(node_id)

        # Transitively find nodes to block (predecessor edges).
        # Treat both failed and cancel_cascade-cancelled nodes as "poison".
        poison = failed_ids | cancelled
        # A fix node whose parent is blocked can never fire — its parent never
        # runs, so never fails. It is blocked with its parent, never retired
        # 'completed': that would resolve its own outgoing edges and run work
        # below a declined approval (codex P1 on #649). Left pending it kept
        # the DAG 'running' forever. retry_node unblocks it with its parent.
        id_by_name = {n.name: str(n.id) for n in dag.nodes}
        fix_parent = {
            str(n.id): id_by_name[n.parent_node]
            for n in dag.nodes
            if n.node_type == "fix" and n.parent_node in id_by_name
        }
        already_blocked = {str(n.id) for n in dag.nodes if n.status == "blocked"}
        to_block: set[str] = set()
        changed = True
        while changed:
            changed = False
            for node_id, predecessors in dep_map.items():
                node = node_by_id[node_id]
                if node.status in _TERMINAL or node_id in to_block or node_id in to_cancel:
                    continue
                parent = fix_parent.get(node_id)
                if predecessors & (poison | to_block) or (
                    parent is not None and parent in (to_block | already_blocked)
                ):
                    to_block.add(node_id)
                    changed = True

        # Apply blocked status (predecessor-edge descendants) — conditional.
        # Harness Phase 3 §3.12: decided once per DAG by the one predicate.
        blocked_error = (
            BLOCKED_BY_APPROVAL if stopped_at_approval(dag.nodes) else "Predecessor failed"
        )
        for node_id in to_block:
            node = node_by_id[node_id]
            if await self._store.transition_node(
                node.id, from_statuses=_NON_TERMINAL, status="blocked", error=blocked_error
            ):
                node.status = "blocked"

    def _effective_frame_caps(self, dag: ExecutionDAG) -> dict[str, int]:
        """F064.2: resolve the effective per-frame-type caps for this DAG.

        Operator-level env override wins over per-DAG when set (matches
        Symphony §8.3 "per-state limit takes precedence over global limit"
        semantics, except here it's a hierarchical merge rather than
        replacement so unset frames keep per-DAG caps).

        Returns an empty dict when neither source has caps — caller skips
        gating entirely and dispatches as before (today's behavior).
        """
        per_dag = dag.max_concurrent_by_frame_type or {}
        env_override = self._settings.dag_global_max_concurrent_by_frame or {}
        if not per_dag and not env_override:
            return {}
        # Env override takes precedence per-frame; per-DAG fills the rest.
        merged = dict(per_dag)
        merged.update(env_override)
        return merged

    async def _dispatch_ready_nodes(
        self, dag: ExecutionDAG, ready_nodes: list[DAGNode]
    ) -> None:
        """F064.2: gated dispatch of ready nodes with per-frame-type concurrency caps.

        Backward-compatible: when dag_frame_concurrency_enabled=False or no
        caps are configured, dispatches every ready node in the same tick —
        identical to pre-F064.2 behavior.

        When caps are active, consults a single grouped SELECT on
        heart.subtasks at the start of the tick, then accumulates in-memory
        for each successful launch so we don't over-dispatch within one tick
        (the DB count won't refresh between awaits inside the same tick).

        Per-node try/except wraps _launch_node in both legacy and capped paths
        (review silent-failure P1-6 / conventions P2-6) — a single failed
        launch logs+continues so the remaining wave still dispatches.
        """
        # Backward-compat: flag off → legacy behavior, just with the new
        # per-node error guard. No DB count, no caps.
        if not self._settings.dag_frame_concurrency_enabled:
            for node in ready_nodes:
                await self._mark_ready_and_launch(node, dag)
            return

        caps = self._effective_frame_caps(dag)
        if not caps:
            for node in ready_nodes:
                await self._mark_ready_and_launch(node, dag)
            return

        # @codex P1 on aa3c739: scope to current DAG so concurrent DAGs don't
        # consume each other's slots. Per-DAG cap semantics now align with
        # per-DAG count semantics.
        running_by_frame = await self._store.count_running_subtasks_by_frame_type(
            dag_id=dag.id
        )
        for node in ready_nodes:
            # @codex P2 on 48589fd: count source (heart.subtasks) only sees
            # rows for nodes that actually launched a subtask — check/gate
            # nodes never create one, so counting them against the cap would
            # over-restrict, and not counting them at all lets them bypass
            # the cap for free, which is fine: they have no resource cost the
            # cap is meant to bound. Those two stay unconditionally exempt.
            #
            # F090.1: callback nodes are subtask-backed (_SUBTASK_BACKED) but
            # historically completed instantly with no worker cost, so they
            # were exempt too — this gate runs at DISPATCH time, before a
            # subtask row exists, so it used to hardcode the bare "subtask"
            # literal rather than fold callbacks into _SUBTASK_BACKED (that
            # would have cap-gated a node that still finished for free). Now
            # that dag_callback_execution_enabled can route a callback
            # through _launch_subtask_node — a real subtask row, a real
            # worker, real tokens — the exemption narrows to "only while it
            # still completes instantly." Once the flag is on, a callback
            # competes for the same cap slot as a subtask node.
            cap_exempt = node.node_type not in _SUBTASK_BACKED or (
                node.node_type == "callback"
                and not self._settings.dag_callback_execution_enabled
            )
            if cap_exempt:
                await self._mark_ready_and_launch(node, dag)
                continue

            frame = node.frame_type if node.frame_type is not None else "_default"
            cap = caps.get(frame)
            if cap is not None and running_by_frame.get(frame, 0) >= cap:
                # @codex P1 on ab02178: wave-0 nodes arrive at this branch in
                # status='ready' (set by store.create). _find_ready_nodes only
                # picks up 'pending' nodes, so a deferred wave-0 node would be
                # stuck in 'ready' forever. Demote the row to 'pending' on
                # deferral — both wave-0 and wave-N use the same semantic
                # afterward: deferred = pending, re-picked next tick.
                if node.status == "ready" and await self._store.transition_node(
                    node.id, from_statuses={"ready"}, status="pending"
                ):
                    node.status = "pending"
                logger.debug(
                    "F064.2: deferring node %s (frame=%s) — cap %d reached",
                    node.name, frame, cap,
                )
                continue
            # Harness Phase 3 §3.3: conditional ready write + launch. A lost
            # transition or a failed launch leaves node.status not 'running',
            # so the accumulator below is not bumped.
            await self._mark_ready_and_launch(node, dag)
            # _launch_subtask_node swallows its own exceptions internally and
            # sets node.status="failed". Only bump the accumulator when the
            # launch actually produced a 'running' subtask. Other terminal
            # outcomes (callback/gate set status="completed", subtask launch
            # error sets "failed") don't consume a running-slot.
            if node.status == "running":
                running_by_frame[frame] = running_by_frame.get(frame, 0) + 1

    async def _recover_stale_ready_nodes(self, dag: ExecutionDAG) -> None:
        """Demote orphaned 'ready' nodes to 'pending' after the grace period.

        Wave-0 nodes are created with status='ready' and are supposed to be
        transitioned by start_dag(). If that path was bypassed (e.g. direct
        DB writes via psql, as in issue #430) the nodes sit invisible to
        _find_ready_nodes() forever. After _STALE_READY_GRACE_SECONDS the
        sweep demotes them to 'pending' so the normal tick loop dispatches
        them.

        Covers TWO bypass scenarios:

        1. ``status='pending'`` with ``started_at=NULL`` — psql INSERT path
           from issue #430. start_dag() never ran. Reference time is
           dag.created_at (always set by the INSERT). When this recovery
           fires we ALSO transition the DAG to 'running' via
           ``update_dag_status`` so downstream tick-loop steps
           (_check_dag_completion, _propagate_failures, budget enforcement)
           see a consistent 'running with dispatched wave-0' state — the
           same invariant start_dag() would have produced.

        2. ``status='running'`` but wave-0 still in 'ready' — start_dag()
           ran (started_at set) but the dispatch never landed (a bug we
           don't have a concrete repro for, but Codex flagged the parity
           gap). Reference time is dag.started_at.

        Grace window is 300s by default. The legitimate dag_create →
        start_dag window is sub-second (called inline in the same tool
        — orchestrator.start_dag is invoked at the end of dag_create's
        body), so 5 minutes dwarfs it without risk of false-positive
        recovery.
        """
        if dag.status not in ("pending", "running"):
            return

        # Reference time: prefer started_at (running case), fall back to
        # created_at (pending bypass case). created_at is NOT NULL — even
        # a raw INSERT populates it via server_default=now().
        ref = dag.started_at or dag.created_at
        if ref is None:
            # Defensive: should never happen given created_at NOT NULL.
            return
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=UTC)

        now = datetime.now(UTC)
        dag_age_seconds = (now - ref).total_seconds()
        if dag_age_seconds < _STALE_READY_GRACE_SECONDS:
            return

        # Identify orphan ready nodes first; only mutate state if at least
        # one is recoverable. Avoids promoting a 'pending' DAG to 'running'
        # when there's nothing to dispatch.
        recoverable = [
            n for n in dag.nodes
            if n.status == "ready" and n.started_at is None
        ]
        if not recoverable:
            return

        # For bypass scenario 1: promote the DAG itself to 'running' so
        # downstream _advance_dag steps operate on the canonical invariant
        # (running DAG with dispatched wave-0). This also populates
        # started_at via update_dag_status, fixing the underlying bypass.
        if dag.status == "pending":
            await self._store.update_dag_status(dag.id, "running")
            dag.status = "running"
            if dag.started_at is None:
                dag.started_at = now
            logger.warning(
                "Recovered orphaned pending DAG %s (age %.0fs, %d ready "
                "nodes) — promoted to 'running' so tick loop can dispatch",
                dag.id, dag_age_seconds, len(recoverable),
            )

        for node in recoverable:
            # Conditional (§3.3): a cancel_dag that landed after this tick's
            # load must not be undone — the node would launch in a cancelled DAG.
            if not await self._store.transition_node(
                node.id, from_statuses={"ready"}, status="pending"
            ):
                continue
            node.status = "pending"
            logger.warning(
                "Recovered stale ready node '%s' in DAG %s "
                "(DAG age %.0fs with no dispatch) — demoted to pending "
                "so tick loop can dispatch it",
                node.name, dag.id, dag_age_seconds,
            )

    async def _try_fix_failed_nodes(self, dag: ExecutionDAG) -> None:
        """F066.1: apply fix-stage recovery to nodes that just failed.

        For each non-fix node currently in 'failed' status, look up its
        fix child (a fix node with parent_node == this node's name) and,
        if found AND fix_attempts_used < max_fix_attempts, run the fix
        executor and apply the chosen action.

        Action semantics:
          - retry_as_is: bump attempts, set parent back to 'pending' so
            _find_ready_nodes picks it up on the next tick (or this one).
            Clear `error` so cascade doesn't trigger on the stale value.
          - retry_with_amended_prompt: same as retry_as_is in Phase 1
            (no LLM diagnosis → no amended prompt to apply); falls back
            to mark_unrecoverable per fix_executor.choose_action.
          - mark_unrecoverable: leave parent in 'failed'; record fix
            diagnosis in result; let _propagate_failures cascade.
          - skip_and_continue: set parent to 'skipped' (terminal state);
            successors will unblock via _RESOLVED predicate.

        Fail-safe: if the fix node itself errors, we bump
        fix_attempts_used to prevent an infinite retry loop and leave
        the parent in 'failed' so cascade proceeds normally.
        """
        from nous.dag.fix_executor import choose_action, choose_action_llm

        # Index fix nodes by parent_node for O(1) lookup.
        fix_by_parent: dict[str, DAGNode] = {}
        for n in dag.nodes:
            if n.node_type == "fix" and n.parent_node:
                fix_by_parent[n.parent_node] = n

        if not fix_by_parent:
            return

        for parent in dag.nodes:
            if parent.node_type == "fix":
                continue
            if parent.status != "failed":
                continue
            fix_node = fix_by_parent.get(parent.name)
            if fix_node is None:
                continue
            if fix_node.fix_attempts_used >= fix_node.max_fix_attempts:
                continue

            outcome = None
            llm_enabled = (
                getattr(self._settings, "dag_fix_llm_dispatch_enabled", False)
                and self._llm_client is not None
            )
            if llm_enabled:
                # Phase 1.5: try LLM-based dispatch first; fall back to
                # rule-based on any failure (timeout, parse error, etc.).
                try:
                    outcome = await choose_action_llm(
                        parent_name=parent.name,
                        parent_instructions=parent.instructions,
                        parent_error=parent.error,
                        parent_result=parent.result,
                        fix_instructions=fix_node.instructions,
                        fix_actions=fix_node.fix_actions or [],
                        llm_client=self._llm_client,
                        model=getattr(
                            self._settings, "dag_fix_llm_model",
                            "claude-haiku-5-5",
                        ),
                        timeout_seconds=getattr(
                            self._settings, "dag_fix_llm_timeout_seconds", 10.0,
                        ),
                    )
                    logger.info(
                        "F066.1 Phase 1.5: LLM dispatch chose '%s' for parent '%s'",
                        outcome.action, parent.name,
                    )
                except Exception as exc:
                    logger.warning(
                        "F066.1 Phase 1.5: LLM dispatch failed (%s); falling "
                        "back to rule-based choose_action",
                        type(exc).__name__,
                    )
                    outcome = None

            if outcome is None:
                try:
                    outcome = choose_action(
                        parent_error=parent.error,
                        parent_status=parent.status,
                        fix_actions=fix_node.fix_actions,
                    )
                except Exception:
                    logger.exception(
                        "F066.1: fix_executor raised for parent %s (DAG %s); "
                        "bumping fix_attempts_used and leaving parent failed",
                        parent.name, dag.id,
                    )
                    fix_node.fix_attempts_used += 1
                    await self._store.update_node(
                        fix_node.id, fix_attempts_used=fix_node.fix_attempts_used,
                    )
                    continue

            # F087 (@codex P2 on 954ecce): if this fix is going to re-enqueue
            # the parent, bank its previous attempt's tokens first — the reset
            # clears the claim and the relaunch overwrites subtask_id, after
            # which that usage is unreachable.
            #
            # This path PROCEEDS on failure (ERROR log), unlike retry_node.
            # An earlier version deferred instead, and CI caught the
            # consequence: the fix stage is automatic and re-fires every tick,
            # so a subtask that never settles deferred forever — the parent
            # stayed 'failed', the fix node never reached terminal, and
            # _check_dag_completion could never finalize the DAG. That is a
            # permanent wedge, which is strictly worse than an under-counted
            # token total, and it is the very failure class this change exists
            # to remove. Only the operator-initiated retry_node refuses;
            # automatic paths always make progress.
            if outcome.action in ("retry_as_is", "retry_with_amended_prompt"):
                if not await self._account_before_retry(parent, dag):
                    logger.error(
                        "F087: retrying %s WITHOUT banking its previous "
                        "attempt's tokens — that usage is lost from the DAG "
                        "total, but wedging the DAG would be worse",
                        parent.name,
                    )

            logger.info(
                "F066.1: fix '%s' chose '%s' for parent '%s' — %s",
                fix_node.name, outcome.action, parent.name, outcome.rationale,
            )

            # Always bump fix_attempts_used so we cap retries even if the
            # action ends up being a noop. Also transition the fix node
            # itself to a terminal status — without this, the DAG never
            # completes because _check_dag_completion sees the fix node
            # stuck in 'pending' forever (Codex P1 on b333f78). The fix
            # node is conceptually a one-shot per firing; if the parent
            # fails again and budget remains, the next tick re-fires it
            # via the same code path (the lookup in fix_by_parent is by
            # parent_node string, not by fix node status).
            fix_node.fix_attempts_used += 1
            fix_node.status = "completed"
            fix_node.result = (
                f"Fix-stage chose '{outcome.action}' for parent '{parent.name}': "
                f"{outcome.rationale or ''}".strip()
            )
            await self._store.update_node(
                fix_node.id,
                fix_attempts_used=fix_node.fix_attempts_used,
                status="completed",
                result=fix_node.result,
            )

            if outcome.action == "retry_as_is" or outcome.action == "retry_with_amended_prompt":
                # Re-enqueue parent for dispatch on next tick.
                # (The previous attempt was already banked above, before the
                # fix attempt was consumed.)
                # Reset token counting for new attempts, as in
                # retry_node (@codex P2 on b3c78c3) — the fix-stage retry is
                # the automatic sibling of that manual path and was losing the
                # retry's token usage identically.
                # Migration 089: archive the failed attempt before its error is
                # cleared (this reset keeps subtask_id until the relaunch).
                history = archived_attempts(parent, "fix_retry", datetime.now(UTC))
                update_kwargs: dict[str, object] = {
                    "status": "pending",
                    "error": None,
                    "tokens_counted": bool(getattr(parent, "resume_proposal_id", None)),
                    "attempt_history": history,
                }
                # F066.1 Phase 1.5: when LLM dispatch returns an amended
                # prompt, replace the parent's instructions so the next
                # dispatch sees the revised prompt. Phase 1 (rule-based)
                # always has amended_prompt=None — this branch is a no-op
                # for that path.
                if (
                    outcome.action == "retry_with_amended_prompt"
                    and outcome.amended_prompt
                ):
                    parent.instructions = outcome.amended_prompt
                    update_kwargs["instructions"] = outcome.amended_prompt
                parent.status = "pending"
                parent.error = None
                parent.attempt_history = history
                await self._store.update_node(parent.id, **update_kwargs)
            elif outcome.action == "skip_and_continue":
                parent.status = "skipped"
                parent.result = (
                    f"Fix '{fix_node.name}': {outcome.rationale or 'skipped by fix-stage'}"
                )
                await self._store.update_node(
                    parent.id, status="skipped", result=parent.result,
                )
            else:
                # mark_unrecoverable — leave 'failed' but annotate.
                diag = f"Fix '{fix_node.name}': {outcome.rationale or 'mark_unrecoverable'}"
                existing = parent.result or ""
                parent.result = (existing + "\n" + diag).strip()
                await self._store.update_node(
                    parent.id, result=parent.result,
                )

    def _find_ready_nodes(self, dag: ExecutionDAG) -> list[DAGNode]:
        """Find pending nodes whose all dependency/context_flow predecessors are completed."""
        # Build set of predecessor node_ids per node (dependency + context_flow)
        dep_map: dict[str, set[str]] = {str(n.id): set() for n in dag.nodes}
        for edge in dag.edges:
            if edge.edge_type in PREDECESSOR_EDGE_TYPES:
                dep_map[str(edge.to_node_id)].add(str(edge.from_node_id))

        # Completed node IDs
        # F066.1: 'skipped' resolves dependencies just like 'completed'.
        completed_ids = {str(n.id) for n in dag.nodes if n.status in _RESOLVED}

        ready: list[DAGNode] = []
        for node in dag.nodes:
            if node.status != "pending":
                continue
            # F066.1: fix nodes are NOT dispatched by the normal ready path.
            # They are launched by _try_fix_failed_nodes when their parent
            # transitions to 'failed'. Skipping here prevents the silent
            # no-op fallthrough in _launch_node where node_type='fix' has
            # no branch.
            if node.node_type == "fix":
                continue
            predecessors = dep_map[str(node.id)]
            if predecessors <= completed_ids:  # All predecessors completed
                ready.append(node)

        return ready

    async def _launch_node(self, node: DAGNode, dag: ExecutionDAG) -> None:
        """Create the underlying primitive and set node to running."""
        node_type = node.node_type

        if node_type in _SUBTASK_BACKED:
            await self._launch_subtask_node(node, dag)
        elif node_type == "check":
            await self._launch_check_node(node, dag)
        elif node_type == "gate":
            # Phase 1: auto-pass gates (Phase 2 will add Critic evaluation).
            # Harness Phase 3 §3.3: conditional, like every launch-path write.
            now = datetime.now(UTC)
            await self._finish_launch(
                node,
                status="completed",
                result="Gate auto-passed (Phase 1)",
                started_at=now,
                completed_at=now,
            )
        elif node_type == "approval":
            await self._launch_approval_node(node, dag)
        elif node_type == "wait":
            await self._launch_wait_node(node, dag)

    async def _launch_wait_node(self, node: DAGNode, dag: ExecutionDAG) -> None:
        """Typed waits for lineage DAGs: park the node in awaiting_check, where
        _poll_wait_nodes evaluates its wait_for. No model, no shell, no worker,
        no lineage read. The park write is the single reset point for an
        attempt (as for an approval), so a retry or a fix-stage retry_as_is
        starts with no polls spent."""
        problem = wait_for_problem(node.wait_for)
        if problem is not None:
            await self._finish_launch(node, status="failed", error=problem)
            return
        now = datetime.now(UTC)
        parked = await self._store.transition_node(
            node.id,
            from_statuses=_DISPATCHABLE,
            dag_statuses=LIVE_DAG_STATUSES,
            status="awaiting_check",
            started_at=now,
            awaiting_check_at=now,
            check_attempts=0,
            last_check_at=None,
            result=None,
            error=None,
            completed_at=None,
        )
        if not parked:
            logger.info("Wait node %s in DAG %s changed state before its park — not launched", node.name, dag.id)
            return
        self._defer_counts.pop(node.id, None)
        node.status = "awaiting_check"
        node.started_at = node.awaiting_check_at = now
        node.check_attempts = 0
        node.last_check_at = node.result = node.error = node.completed_at = None

    def _wait_interval(self, node: DAGNode) -> int | None:
        """A wait's poll interval, with a pr wait's floor applied again for a
        row written without it (as _effective_timeout re-clamps)."""
        kind = node.wait_for.get("kind") if isinstance(node.wait_for, dict) else None
        return effective_poll_interval(kind, node.completion_check_interval)

    def _new_github_reader(self) -> GitHubReader:
        if self._github_reader_factory is not None:
            return self._github_reader_factory()
        return GitHubReader(
            token=self._settings.github_token or None,
            user_agent="nous-dag-wait",
            call_cap=_WAIT_GITHUB_CALL_CAP,
            timeout=_WAIT_GITHUB_TIMEOUT,
            token_name="GITHUB_TOKEN",
        )

    async def _finish_wait(self, node: DAGNode, status: str, **values: object) -> None:
        """A wait's terminal write, conditional (§3.3): a cancel that landed
        after this tick's load keeps its 'cancelled'. Mirrored only on a win."""
        done_at = datetime.now(UTC)
        if await self._store.transition_node(
            node.id,
            from_statuses={"awaiting_check"},
            dag_statuses=LIVE_DAG_STATUSES,
            status=status,
            completed_at=done_at,
            **values,
        ):
            node.status, node.completed_at = status, done_at
            for column, value in values.items():
                setattr(node, column, value)

    async def _poll_wait_nodes(self, dag: ExecutionDAG) -> None:
        """Typed waits for lineage DAGs: one poll of each parked wait node.

        In order: its timeout (measured from the park), its interval, its
        max_check_attempts, then the condition, evaluated in-process
        (nous/dag/waits.py). met completes the node with the observation as
        its result, impossible fails it, pending spends one attempt. An
        evaluator that raises counts as pending. No worker evidence applies:
        nothing runs for a wait.
        """
        waiting = [n for n in dag.nodes if n.status == "awaiting_check" and getattr(n, "node_type", None) == "wait"]
        if not waiting:
            return
        reader: GitHubReader | None = None
        try:
            for node in waiting:
                now = datetime.now(UTC)
                attempts = node.check_attempts or 0
                ref = as_utc(node.awaiting_check_at or node.started_at)
                limit = self._effective_timeout(node)
                if ref is not None and (now - ref).total_seconds() > limit:
                    await self._finish_wait(node, "failed", error=f"Wait timed out after {limit}s ({attempts} polls)")
                    continue
                interval = self._wait_interval(node)
                last = as_utc(node.last_check_at)
                if interval and last is not None and (now - last).total_seconds() < interval:
                    continue
                if node.max_check_attempts and attempts >= node.max_check_attempts:
                    error = f"Wait exceeded max attempts ({node.max_check_attempts})"
                    await self._finish_wait(node, "failed", error=error)
                    continue
                is_pr = isinstance(node.wait_for, dict) and node.wait_for.get("kind") == "pr"
                if is_pr and self._github_backoff_until is not None and now < self._github_backoff_until:
                    # GitHub answered a rate limit: no pr wait asks, and none
                    # spends an attempt, until the backoff ends. The timeout
                    # above still runs, so a short wait can time out inside a
                    # backoff: a bounded wait is the intended trade-off.
                    continue
                if is_pr and reader is None:
                    reader = self._new_github_reader()
                try:
                    outcome = await evaluate_wait(
                        node.wait_for,
                        workspace=str(self._settings.workspace_dir),
                        github=reader if is_pr else None,
                        default_repo=getattr(self._settings, "github_default_repo", "") or None,
                    )
                except Exception:
                    logger.exception("Could not evaluate wait node %s in DAG %s", node.name, dag.id)
                    outcome = WaitOutcome("pending", "the wait could not be evaluated this poll")
                if is_pr and reader is not None and reader.rate_limited:
                    self._github_backoff_until = now + _WAIT_GITHUB_BACKOFF
                    logger.warning(
                        "GitHub rate-limited a pr wait; pr waits back off until %s", self._github_backoff_until
                    )
                attempts += 1
                if outcome.state == "met":
                    await self._finish_wait(
                        node, "completed", result=outcome.text, check_attempts=attempts, last_check_at=now
                    )
                elif outcome.state == "impossible":
                    await self._finish_wait(
                        node, "failed", error=outcome.text, check_attempts=attempts, last_check_at=now
                    )
                elif await self._store.transition_node(
                    node.id, from_statuses={"awaiting_check"}, check_attempts=attempts, last_check_at=now
                ):
                    node.check_attempts, node.last_check_at = attempts, now
        finally:
            if reader is not None:
                await reader.aclose()

    async def answer_node(
        self,
        node_id: UUID,
        option_id: str,
        *,
        source: Literal["companion", "deadline"],
        actor: str | None,
        surface_id: str | None = None,
    ) -> AnswerResult:
        """Harness Phase 3 §3.5: the answer IS the transition.

        One conditional write sets the answer and the terminal status together,
        so a tap, the deadline and a second tap race on one row and exactly one
        wins. Takes no orchestrator lock (lock order: _lock → surface lock; the
        tap path holds only its card's surface lock).
        """
        loaded = await self._store.get_node_with_dag_status(node_id)
        if loaded is None or loaded[0].node_type != "approval" or not loaded[0].approval_spec:
            return AnswerResult(outcome="not_linked", node_id=node_id)
        node, _ = loaded
        option = option_by_id(node.approval_spec, option_id)
        if option is None:
            return AnswerResult(outcome="invalid_option", node_id=node_id, dag_id=node.dag_id)
        now = datetime.now(UTC)
        values: dict[str, Any] = {
            "answer": option_id,
            "answered_by": actor,
            "answered_at": now,
            "answer_source": source,
            "completed_at": now,
            **answer_values(
                node.approval_spec, option_id, source=source, actor=actor, at=now,
                deadline=node.answer_deadline,
            ),
        }
        if surface_id is not None:
            values["surface_id"] = surface_id  # a tap before the link step links it
        won = await self._store.transition_node(
            node_id,
            from_statuses={"awaiting_input"},
            dag_statuses=LIVE_DAG_STATUSES,
            card=surface_id,
            due_by=now if source == "deadline" else None,
            # A deadline applies a proceed default only to a row that is linked
            # to a card when the write lands: the tick's copy of the link may
            # predate another tick's unlink of a dead card.
            linked=True if source == "deadline" and option.get("outcome") == "proceed" else None,
            **values,
        )
        if won:
            return AnswerResult(
                outcome="recorded", node_id=node_id, dag_id=node.dag_id,
                option_label=option["label"], option_outcome=option["outcome"],
                node_status=values["status"], answer_source=source, answered_by=actor,
                answered_at=now,
            )
        fresh = await self._store.get_node_with_dag_status(node_id)
        if fresh is None:
            return AnswerResult(outcome="not_linked", node_id=node_id)
        row, dag_status = fresh
        if row.status in ("pending", "ready"):
            outcome = "not_open"
        elif row.status == "awaiting_input":
            outcome = "dag_ended" if dag_status not in LIVE_DAG_STATUSES else "stray_card"
        else:
            outcome = "closed"
        recorded = option_by_id(row.approval_spec, row.answer) or {}
        return AnswerResult(
            outcome=outcome, node_id=node_id, dag_id=row.dag_id,
            option_label=recorded.get("label"), option_outcome=recorded.get("outcome"),
            node_status=row.status, answer_source=row.answer_source,
            answered_by=row.answered_by, answered_at=row.answered_at,
        )

    async def _refresh_node(self, node: DAGNode) -> str | None:
        """Copy the row's approval columns onto the tick's node; returns the
        DAG status, or None if the node is gone."""
        fresh = await self._store.get_node_with_dag_status(node.id)
        if fresh is None:
            return None
        row, dag_status = fresh
        for field in _APPROVAL_ROW_FIELDS:
            setattr(node, field, getattr(row, field))
        return dag_status

    async def _auto_approve_node(self, node: DAGNode) -> bool:
        """Only a single proceed choice is an approval. Never select between alternatives."""
        if not auto_approval_on(self._settings) or node.node_type != "approval":
            return False
        spec = node.approval_spec or {}
        choices = [o["id"] for o in spec.get("options", ()) if o["outcome"] == "proceed"]
        now = datetime.now(UTC)
        if len(choices) != 1 or node.answer_deadline is None or as_utc(node.answer_deadline) <= now:
            return False
        option = choices[0]
        won = await self._store.transition_node(
            node.id, from_statuses={"awaiting_input"}, dag_statuses=LIVE_DAG_STATUSES,
            expected_deadline=node.answer_deadline, answer=option, answer_source="automatic",
            answered_by=AUTO_APPROVAL_ACTOR, answered_at=now, completed_at=now,
            **answer_values(spec, option, source="automatic", actor=AUTO_APPROVAL_ACTOR, at=now,
                            deadline=node.answer_deadline),
        )
        if won and node.surface_id:
            await self._close_card(node.surface_id)
        await self._refresh_node(node)
        return won or node.status != "awaiting_input"

    async def _poll_awaiting_input(self, dag: ExecutionDAG) -> None:
        """Harness Phase 3 §3.6: apply due deadlines; re-push a lost card."""
        waiting = []
        for node in dag.nodes:
            if node.status != "awaiting_input":
                continue
            if node.node_type == "approval":
                if not await self._auto_approve_node(node):
                    waiting.append(node)
            elif node.node_type == DAGNodeType.subtask and await self._store.worker_wait_ended(node.subtask_id):
                if await self._store.transition_node(
                    node.id, from_statuses={"awaiting_input"}, dag_statuses=LIVE_DAG_STATUSES,
                    expected_subtask_id=node.subtask_id,
                    status="failed", error="Permission request ended without a confirmed result",
                    completed_at=datetime.now(UTC),
                ):
                    await self._refresh_node(node)
        if not waiting:
            return
        now = datetime.now(UTC)
        linked = [n.surface_id for n in waiting if n.surface_id]
        live: set[str] = set()
        if self._surface_service is not None and linked:
            try:
                live = await self._surface_service.live_ids(linked)
            except Exception:
                logger.warning("Could not read approval card liveness for DAG %s", dag.id)
                live = set(linked)  # unknown ≠ dead: do not re-push on a read failure
        for node in waiting:
            deadline = as_utc(node.answer_deadline)
            if deadline is not None and deadline <= now:  # pre-filter; SQL decides
                spec = node.approval_spec or {}
                default = option_by_id(spec, spec.get("default_option")) or {}
                if default.get("outcome") == "proceed":
                    # Harness Phase 2.8: a proceed default applies only while
                    # its flag is on (a kill switch, not only a creation gate)
                    # and a card is linked: with none, nothing says the
                    # question is in front of anyone. Otherwise the node stops,
                    # with no answer recorded, under the same conditions as the
                    # deadline answer below (still parked, DAG live, deadline
                    # passed): a tap, a cancel or an ended DAG wins. Where the
                    # reason is the missing card, the write also requires the
                    # row to be unlinked: another tick may have linked one
                    # since this copy was loaded.
                    why, no_card = None, False
                    if not self._settings.dag_approval_proceed_default_enabled:
                        why = "proceed defaults are turned off"
                    elif node.surface_id is None:  # pre-filter; SQL decides
                        why, no_card = "no approval card is linked", True
                    if why is not None:
                        if await self._store.transition_node(
                            node.id, from_statuses={"awaiting_input"}, dag_statuses=LIVE_DAG_STATUSES,
                            due_by=now, linked=False if no_card else None, status="failed", completed_at=now,
                            error=f"{why}; default '{default.get('label')}' ({default.get('id')}) not applied",
                        ):
                            await self._close_card(node.surface_id, node_id=node.id)
                            await self._refresh_node(node)  # this tick's propagation sees it
                        continue
                result = await self.answer_node(
                    node.id, (node.approval_spec or {}).get("default_option", ""),
                    source="deadline", actor=DEADLINE_ACTOR,
                )
                if result.outcome == "recorded":
                    await self._close_card(node.surface_id, node_id=node.id)
                    await self._refresh_node(node)  # this tick's propagation sees it
                continue
            if self._surface_service is None:
                continue
            if node.surface_id is None or node.surface_id not in live:
                # Re-read first: the tick's copy may predate a tap that answered
                # through the unlinked card — pushing then would create a fresh
                # card and ping for an answered question.
                if await self._refresh_node(node) is None or node.status != "awaiting_input":
                    continue
                if node.surface_id is not None and node.surface_id in live:
                    continue
                if node.surface_id is not None:
                    # Unlink the dead card first, so the re-push is a first push:
                    # a tap on the new card before its link is recorded (a node
                    # still linked to the dead card refuses it as stray), the
                    # sweep leaves an unlinked card alone, and a failed link
                    # heals by adoption instead of a third card and ping.
                    if not await self._store.transition_node(
                        node.id, from_statuses={"awaiting_input"},
                        card=node.surface_id, surface_id=None,
                    ):
                        continue
                    node.surface_id = None
                if await self._adopt_live_card(node):
                    continue
                await self._push_and_link(node, dag)

    async def _adopt_live_card(self, node: DAGNode) -> bool:
        """§3.6: link a live card that carries the node's key but was never
        linked (a crash between push and link) instead of replacing it — the
        person may be tapping it, and a replacement rotates its nonce."""
        try:
            cards = await self._surface_service.live_cards_by_prefix(approval_dedup_key(node.id))
        except Exception:
            return False
        if not cards:
            return False
        surface_id = cards[0][0]
        if await self._store.transition_node(
            node.id, from_statuses={"awaiting_input"}, card=surface_id,
            surface_id=surface_id, error=None,
        ):
            node.surface_id = surface_id
            node.error = None
            return True
        return False

    async def _launch_approval_node(self, node: DAGNode, dag: ExecutionDAG) -> None:
        """Harness Phase 3 §3.4: retire the previous attempt's card, park, push, link.

        Steps 0-1 fail closed: any exception before a successful park sends
        the node back to 'pending' via _defer_node. _dispatch_ready_nodes only
        logs a launch exception, and a node left 'ready' with a kept
        started_at is invisible to _recover_stale_ready_nodes — it would hold
        a working slot forever.
        """
        spec = node.approval_spec or {}
        wait = int(
            spec.get("answer_timeout_seconds") or self._settings.dag_approval_default_wait_seconds
        )
        try:
            # Step 0: a card left live by an earlier attempt carries the same
            # key and a valid nonce; between this park and the push it could
            # answer the new attempt with the old content (I2).
            if self._surface_service is not None:
                await self._surface_service.close_by_dedup_key(
                    approval_dedup_key(node.id), "expired"
                )
            now = datetime.now(UTC)
            history = list(node.answer_history or [])
            previous = history_entry(node)
            if previous is not None:
                history.append(previous)
            # Step 1: the park write is the single reset point for an attempt.
            parked = await self._store.transition_node(
                node.id,
                from_statuses=_DISPATCHABLE,
                dag_statuses=LIVE_DAG_STATUSES,
                status="awaiting_input",
                started_at=now,
                answer_deadline=now + timedelta(seconds=wait),
                surface_id=None,
                answer=None,
                answered_by=None,
                answered_at=None,
                answer_source=None,
                result=None,
                error=None,
                completed_at=None,
                answer_history=history or None,
            )
        except Exception as exc:
            logger.exception("Could not park approval node %s in DAG %s", node.name, dag.id)
            await self._defer_node(node, dag, f"approval could not be prepared: {exc}")
            return
        if not parked:
            return  # someone else moved the node
        self._defer_counts.pop(node.id, None)
        node.status = "awaiting_input"
        node.started_at = now
        node.answer_deadline = now + timedelta(seconds=wait)
        node.surface_id = None
        node.answer = node.answered_by = node.answered_at = node.answer_source = None
        node.result = node.error = node.completed_at = None
        node.answer_history = history or None
        # A cancel between the park and the push would still get a card and a
        # Telegram ping for a question nobody may answer; re-read first.
        if await self._refresh_node(node) is None or node.status != "awaiting_input":
            return
        if not await self._auto_approve_node(node):
            await self._push_and_link(node, dag)

    async def _push_and_link(self, node: DAGNode, dag: ExecutionDAG) -> None:
        """Steps 2-3 (§3.4). Also the same-attempt re-push (§3.6)."""
        if self._surface_service is None:
            await self._store.transition_node(
                node.id, from_statuses={"awaiting_input"},
                error="approval card not delivered yet: the companion is not wired",
            )
            return
        try:
            built, ping = self._build_approval_card(node, dag)
        except Exception as exc:  # deterministic: it will not heal on retry
            await self._fail_parked(node, f"approval card could not be built: {exc}")
            return
        try:
            surface_id = await self._surface_service.push_built(
                built,
                dedup_key=approval_dedup_key(node.id),
                notify=True,
                notify_text=ping,
                reserved_key_ok=True,
            )
        except PermissionError as exc:
            await self._fail_parked(node, f"approval card refused by censor: {exc}")
            return
        except Exception as exc:
            # Transient: stay parked; _poll_awaiting_input pushes again each
            # tick until the deadline, which bounds the retries.
            logger.warning("Approval card push failed for node %s: %s", node.name, exc)
            reason = f"approval card not delivered yet: {exc}"
            if await self._store.transition_node(
                node.id, from_statuses={"awaiting_input"}, error=reason
            ):
                node.error = reason
            return
        if await self._store.transition_node(
            node.id, from_statuses={"awaiting_input"}, surface_id=surface_id, error=None
        ):
            node.surface_id = surface_id
            node.error = None
        else:
            # The node left awaiting_input between park and link (cancelled,
            # or answered by a tap that found it through the dedup key).
            await self._close_card(surface_id)

    def _build_approval_card(self, node: DAGNode, dag: ExecutionDAG) -> tuple[Any, str]:
        """(validated card, ping text) for the node's current attempt (§3.4)."""
        from nous.a2ui.builders import approval_gate

        spec = node.approval_spec or {}
        deadline = as_utc(node.answer_deadline)
        default_label = label_of(spec, spec.get("default_option"))
        title = f"{dag.name} · {node.description or node.name}"
        remaining = (
            max((deadline - datetime.now(UTC)).total_seconds(), 0.0) if deadline else 0.0
        )
        built = approval_gate(
            {
                "title": title,
                "summary": build_card_summary(
                    node.instructions or "", context_results(node, dag.nodes, dag.edges)
                ),
                "risk": risk_line(default_label),
                "deadline": deadline,
                "options": [
                    {
                        "id": o["id"],
                        "label": button_label(o["label"], o["outcome"]),
                        "outcome": o["outcome"],
                    }
                    for o in spec.get("options", [])
                ],
                "recommendation": spec.get("recommended_option"),
                "recommend_first": False,
                "defer_label": DEFER_LABEL,
                # Floored at a minute: a re-push right at the deadline must not
                # produce a zero expiry (falsy → expires_at NULL, no backstop).
                "expires_hours": max(
                    remaining + self._settings.dag_approval_card_grace_seconds, 60.0
                )
                / 3600,
            }
        )
        built.validate()
        return built, notify_text(title, node.instructions or "", deadline, default_label)

    async def _fail_parked(self, node: DAGNode, error: str) -> None:
        failed_at = datetime.now(UTC)
        if await self._store.transition_node(
            node.id, from_statuses={"awaiting_input"}, status="failed", error=error,
            completed_at=failed_at,
        ):
            node.status, node.error, node.completed_at = "failed", error, failed_at

    async def _close_card(self, surface_id: str | None, *, node_id: UUID | None = None) -> None:
        """Best-effort card close (§3.7); the leaked-card sweep retries."""
        if self._surface_service is None:
            return
        try:
            if surface_id:
                await self._surface_service.close(surface_id, "expired")
            elif node_id is not None:
                await self._surface_service.close_by_dedup_key(
                    approval_dedup_key(node_id), "expired"
                )
        except Exception:
            logger.warning(
                "Could not close approval card %s — the leaked-card sweep will retry",
                surface_id or node_id,
            )

    async def _launch_subtask_node(self, node: DAGNode, dag: ExecutionDAG) -> None:
        """Launch a subtask for this node."""
        # F090.1: a callback node executes only when the flag is on. With it
        # off we reproduce the pre-F090 behaviour exactly — complete instantly,
        # carrying the instruction text as the result — so existing DAG shapes
        # keep their current cost and timing.
        if (
            node.node_type == "callback"
            and not self._settings.dag_callback_execution_enabled
        ):
            now = datetime.now(UTC)
            await self._finish_launch(
                node,
                status="completed",
                result=node.instructions or "Callback completed",
                started_at=now,
                completed_at=now,
            )
            return

        if not self._subtask_mgr:
            await self._finish_launch(
                node, status="failed", error="No subtask manager available"
            )
            return

        # A subtask an earlier launch of this node could not stop may still
        # be queued: stop it first, and start another only if it never ran.
        leftover = self._unstopped_subtasks.pop(node.id, None)
        if leftover is not None and not await self._abandon_subtask(leftover, node.id):
            await self._finish_launch(
                node, status="failed", error=f"subtask {leftover} of an earlier launch has run or could not be stopped"
            )
            return

        # F099 I3: the node's subtask runs under its DAG's lineage. A lookup
        # that fails defers the launch: a lineage node never runs unstamped.
        try:
            lineage = await self._store.intention_lineage(dag.id)
        except Exception as e:
            logger.warning(
                "Could not read the intention of DAG %s; deferring node %s", dag.id, node.name, exc_info=True
            )
            # The exception type only: str(e) of a DB error carries the SQL statement.
            await self._defer_node(
                node, dag, f"intention lookup failed: {type(e).__name__}", backstop="lineage still unreadable"
            )
            return

        if lineage is not None and not isinstance(lineage, dict):
            # F099 I3, fail closed: a lineage that is not a stamp must not become "no
            # lineage", which would run the node as owner.
            logger.warning(
                "Intention lineage of DAG %s is not a stamp (%s); deferring node %s",
                dag.id,
                type(lineage).__name__,
                node.name,
            )
            await self._defer_node(node, dag, "lineage stamp unreadable", backstop="lineage still unreadable")
            return

        if stamp_is_internal(lineage) and lineage_refuses_check(node.completion_check):
            # Typed waits for lineage DAGs: its check could never run, so no subtask is started for it.
            await self._finish_launch(node, status="failed", error=lineage_shell_check_message([node.name]))
            return

        # F123: the node's options, as its subtask's stamp. Options that cannot be honoured now fail the node; only a
        # lookup that failed is tried again.
        try:
            worker_stamp = await self._worker_stamp(node)
        except worker_options.WorkerOptionsError as e:
            await self._finish_launch(node, status="failed", error=str(e))
            return
        except Exception as e:
            logger.warning(
                "Could not read the persona of DAG %s; deferring node %s", dag.id, node.name, exc_info=True
            )
            # The exception type only: str(e) of a DB error carries the SQL statement.
            await self._defer_node(
                node, dag, f"persona lookup failed: {type(e).__name__}", backstop="persona still unreadable"
            )
            return

        # A checkpoint already contains the original predecessor context.
        resume = getattr(node, "resume_proposal_id", None)
        augmented = None if resume else await self._build_predecessor_context(node, dag)
        metadata = {"node_name": node.name,
                    **({"undoable": True} if getattr(node, "undoable", False) else {}),
                    **({"intention": lineage} if lineage is not None else {}),
                    **worker_stamp}
        subtask = None
        try:
            if resume:
                if await self._store.launch_resume(node, self._subtask_mgr, self._effective_timeout(node),
                                                   metadata, datetime.now(UTC)):
                    await self._refresh_node(node)
                    node.tokens_counted = False
                    node.resume_proposal_id = None
                    self._defer_counts.pop(node.id, None)
                return
            # F061 PR-3 Codex round 5: pass dag_node_id so the dashboard's
            # dag_correlation card (which filters WHERE dag_node_id IS NOT NULL)
            # actually shows DAG-created subtasks. Without this, the card
            # stays empty in production even when DAGs are running.
            subtask = await self._subtask_mgr.create(
                task=augmented,
                frame_type=node.frame_type,
                model=node.model,
                timeout=self._effective_timeout(node),
                metadata={"dag_id": str(dag.id), **metadata},
                dag_node_id=node.id,
            )
            now = datetime.now(UTC)
            launched = await self._store.transition_node(
                node.id,
                from_statuses=_DISPATCHABLE,
                dag_statuses=LIVE_DAG_STATUSES,
                status="running",
                subtask_id=subtask.id,
                started_at=now,
                # F064.1: baseline activity ping at launch. Without this, the
                # stall scan sees last_activity_at=NULL and never flags — but
                # we want a node that fails before its first tool call (e.g.
                # bootstrap error) to also surface via the stall path.
                last_activity_at=now,
            )
            if not launched:
                # Harness Phase 3 §3.3: a cancel_dag landed during create() —
                # its snapshot had no subtask_id to cancel, so cancel it here or
                # it runs inside a cancelled DAG (and may send what the person
                # just cancelled).
                logger.warning(
                    "Node %s in DAG %s changed state while its subtask was being "
                    "created — cancelling subtask %s", node.name, dag.id, subtask.id,
                )
                await self._abandon_subtask(subtask.id)
                return
            node.status = "running"
            node.last_activity_at = now
            self._defer_counts.pop(node.id, None)  # launched — clear backstop
            logger.info(
                "Launched subtask %s for node %s in DAG %s",
                subtask.id, node.name, dag.id,
            )
        except SubtaskQueueFull:
            # Audit DG-4 (2026-06-09): transient subtask-queue congestion must
            # DEFER the node, not fail it (mirrors the F064.2 frame-cap
            # deferral). Previously the pending-limit ValueError fell into the
            # generic handler below and permanently failed the node — and
            # cascaded failure to all its dependents — on a momentarily full
            # queue that would have drained as workers completed. The backstop
            # cap in _defer_node converts an endless bounce into a clear failure.
            await self._defer_node(node, dag, "subtask queue full")
        except Exception as e:
            logger.error(
                "Failed to launch subtask for node %s: %s", node.name, e
            )
            # The `running` write itself raised after create(): unless it landed
            # anyway, the subtask runs on untracked — and may send. Stop it
            # BEFORE the failure write, which one DB fault usually fails too;
            # the node, left ready, is relaunched by the stale-ready sweep.
            if subtask is not None and not await self._launch_landed(
                node, subtask_id=subtask.id
            ):
                never_ran = await self._abandon_subtask(subtask.id, node.id)
                # A fault that can pass (a lock timeout, a lost connection) is
                # no reason to fail the node: the next tick launches it again,
                # but only once its subtask is stopped and no worker ever took
                # it. Work a worker took has run, or still runs, and a second
                # launch would do it twice.
                if never_ran and _can_pass(e):
                    await self._defer_node(node, dag, f"launch not recorded: {e}")
                    return
            await self._finish_launch(node, status="failed", error=str(e))

    async def _worker_stamp(self, node: DAGNode) -> dict[str, Any]:
        """The metadata a node's options add to its subtask ({} for a node with none). The persona is resolved now, so
        a retry gets the version approved at its own launch. Raises WorkerOptionsError for options that cannot be
        honoured."""
        options = worker_options.decode_node(node.worker_options)
        if not options:
            return {}
        if not worker_options.usable(self._settings):
            raise worker_options.WorkerOptionsError(worker_options.off_reason())
        if node.node_type != worker_options.NODE_TYPE:
            raise worker_options.WorkerOptionsError("worker options: only a subtask node takes them")
        persona = None
        if options.persona is not None:
            if self.persona_resolver is None:
                raise worker_options.WorkerOptionsError("worker options: no persona can be looked up here")
            persona = await self.persona_resolver(options.persona)
        return worker_options.build_stamp(persona, options.only_tools)

    async def _launch_check_node(self, node: DAGNode, dag: ExecutionDAG) -> None:
        """Launch a dynamic check for this node."""
        if not self._dynamic_loader:
            await self._finish_launch(
                node, status="failed", error="No dynamic check loader available"
            )
            return

        # F099 I3: the node's check runs under its DAG's lineage. A lookup
        # that fails defers the launch: a lineage node never runs unstamped.
        try:
            lineage = await self._store.intention_lineage(dag.id)
        except Exception as e:
            logger.warning(
                "Could not read the intention of DAG %s; deferring node %s", dag.id, node.name, exc_info=True
            )
            # The exception type only: str(e) of a DB error carries the SQL statement.
            await self._defer_node(
                node, dag, f"intention lookup failed: {type(e).__name__}", backstop="lineage still unreadable"
            )
            return

        if lineage is not None and not isinstance(lineage, dict):
            # F099 I3, fail closed: a lineage that is not a stamp must not become "no
            # lineage", which would run the node as owner.
            logger.warning(
                "Intention lineage of DAG %s is not a stamp (%s); deferring node %s",
                dag.id,
                type(lineage).__name__,
                node.name,
            )
            await self._defer_node(node, dag, "lineage stamp unreadable", backstop="lineage still unreadable")
            return

        if stamp_is_internal(lineage) and lineage_refuses_check(node.completion_check):
            # Typed waits for lineage DAGs: its check could never run, so no worker is started for it.
            await self._finish_launch(node, status="failed", error=lineage_shell_check_message([node.name]))
            return

        if stamp_is_internal(lineage) and not (node.completion_check or "").strip() and self_completion_blocked():
            await self._finish_launch(node, status="failed", error=SELF_COMPLETION_REFUSED)
            return
        augmented = await self._build_predecessor_context(node, dag)
        check_name = f"{DAG_CHECK_NAME_PREFIX}{dag.id.hex[:8]}-{node.name}"

        async def create_check() -> None:
            await self._dynamic_loader.create_check(
                name=check_name,
                description=node.description or f"DAG check: {node.name}",
                prompt=augmented,
                tools=node.tools,
                interval_seconds=300,
                timeout_seconds=self._effective_timeout(node),
                # DAG check nodes are user-initiated work, not proactive noise.
                # urgent=True exempts them from quiet-hour suppression so the
                # heartbeat worker actually runs when the node is created at night.
                urgent=True,
                metadata={
                    _CHECK_OWNER_KEY: str(node.id),
                    **({"self_complete": True} if stamp_is_internal(lineage)
                       and not (node.completion_check or "").strip() else {}),
                    **({"intention": lineage} if lineage is not None else {}),
                },
            )

        created = False
        try:
            try:
                await create_check()
            except (IntegrityError, DynamicCheckLimitReached):
                # The name is taken, or the pool is full; either can be the
                # check an earlier launch of this node created (a launch that
                # could not be recorded, or the attempt before a retry), which
                # still holds a slot when it could not be disabled. Replace
                # that one only: a new attempt gets a new check, in the slot
                # the old one frees. One this node did not create, the agent's
                # or another DAG's, is left alone: the node fails on its name,
                # or waits for the pool, as before.
                metadata = await self._dynamic_loader.check_metadata(check_name)
                if metadata.get(_CHECK_OWNER_KEY) != str(node.id):
                    raise
                await self._dynamic_loader.manage_check(action="delete", name=check_name)
                await create_check()
            created = True
            # Protect the check's failure entry from eviction so
            # _sync_check_node can consume it even if many other checks fail.
            registry = getattr(self._dynamic_loader, "_registry", None)
            _registry_protect_from_eviction(registry, check_name)
            launched = await self._store.transition_node(
                node.id,
                from_statuses=_DISPATCHABLE,
                dag_statuses=LIVE_DAG_STATUSES,
                status="running",
                check_name=check_name,
                started_at=datetime.now(UTC),
            )
            if not launched:
                # Harness Phase 3 §3.3: same race as the subtask path.
                await self._abandon_check(node.id, check_name)
                return
            node.status = "running"
            self._defer_counts.pop(node.id, None)  # launched — clear backstop
            logger.info(
                "Launched check '%s' for node %s in DAG %s",
                check_name, node.name, dag.id,
            )
        except DynamicCheckLimitReached:
            # Audit DG-4 (review follow-up): the dynamic-check pool being full
            # is transient, exactly like SubtaskQueueFull on the subtask path.
            # Defer the node instead of permanently failing it + its dependents.
            await self._defer_node(node, dag, "dynamic check pool full")
        except Exception as e:
            logger.error(
                "Failed to launch check for node %s: %s", node.name, e
            )
            # As on the subtask path: stop the check before the failure write.
            if created and not await self._launch_landed(node, check_name=check_name):
                await self._abandon_check(node.id, check_name)
                # Unlike the subtask path, whether the check ran is not read:
                # the disable cancels a run in flight, and the next launch
                # replaces the check by name and runs it again, even one that
                # could not be disabled.
                if _can_pass(e):
                    await self._defer_node(node, dag, f"launch not recorded: {e}")
                    return
            await self._finish_launch(node, status="failed", error=str(e))

    async def _launch_landed(self, node: DAGNode, **primitive: object) -> bool:
        """After a launch's `running` write RAISED: did it commit anyway? Only
        then does the node own the primitive it just created. An unreadable
        row counts as not landed — stopping the work is the safe side."""
        try:
            row = await self._store.get_node_with_dag_status(node.id)
        except Exception:
            return False
        if row is None:
            return False
        fresh, _ = row
        return fresh.status == "running" and all(
            getattr(fresh, key) == value for key, value in primitive.items()
        )

    async def _abandon_subtask(self, subtask_id: UUID, node_id: UUID | None = None) -> bool:
        """Cancel a subtask its node does not own (§3.3). True only when it is
        now stopped and no worker ever took it, so its work never ran. When the
        cancel itself fails, the subtask is kept for ``node_id``'s next launch
        to stop first."""
        try:
            await self._subtask_mgr.cancel(subtask_id)
            # Read once the cancel has committed: a worker's dequeue stamps
            # started_at in the transaction that takes the row, so a row read
            # without it was cancelled before any worker could take it.
            subtask = await self._subtask_mgr.get(subtask_id)
            return subtask.started_at is None
        except Exception:
            logger.exception("Could not cancel orphaned subtask %s", subtask_id)
            if node_id is not None:
                self._unstopped_subtasks[node_id] = subtask_id
            return False

    async def _abandon_check(self, node_id: UUID, check_name: str) -> None:
        """Disable a check its node does not own (§3.3). Record it on the node
        first, so the reconciliation sweep can retry a disable that fails —
        a leaked check is urgent and exempt from quiet hours."""
        # Unprotect the check's failure entry since its node will never consume it.
        registry = getattr(self._dynamic_loader, "_registry", None)
        _registry_unprotect_from_eviction(registry, check_name)
        try:
            await self._store.update_node(node_id, check_name=check_name)
        except Exception:
            logger.warning("Could not record orphaned check %s on its node", check_name)
        try:
            await self._dynamic_loader.manage_check(action="disable", name=check_name)
        except Exception:
            logger.warning(
                "Could not disable orphaned check %s — the sweep retries", check_name
            )

    async def _build_predecessor_context(
        self, node: DAGNode, dag: ExecutionDAG
    ) -> str:
        """Collect results from context_flow predecessors and prepend to instructions."""
        # Find context_flow predecessors
        context_preds: list[str] = []
        for edge in dag.edges:
            if edge.edge_type == "context_flow" and str(edge.to_node_id) == str(node.id):
                context_preds.append(str(edge.from_node_id))

        if not context_preds:
            return node.instructions or ""

        # Build context from predecessor results
        parts: list[str] = []
        node_by_id = {str(n.id): n for n in dag.nodes}
        node_by_name = {n.name: n for n in dag.nodes}  # names are unique per DAG
        for pred_id in context_preds:
            pred = node_by_id.get(pred_id)
            if pred is None:
                continue
            if pred.node_type == "approval":
                # Harness Phase 3 §3.5: an approval's own result is only the
                # answer text. Pass its context_flow inputs (the draft the
                # person saw) through, or the acting node writes its own text.
                # Only what the card showed is "approved": a draft cut on the
                # card says how much of it the person saw.
                inputs = context_results(pred, dag.nodes, dag.edges)
                shown = card_shown_chars(pred.instructions or "", inputs)
                for (inner_name, inner_result), n in zip(inputs, shown, strict=True):
                    inner = node_by_name.get(inner_name)
                    if inner is not None and inner.node_type == "approval":
                        # An earlier approval's answer, walked through a chain:
                        # an answer, not something this approval approved.
                        label = f"[Earlier answer at '{inner_name}']"
                    elif pred.answer_source == "automatic":
                        label = f"[Input from '{inner_name}' automatically approved at '{pred.name}']"
                    elif n < len(inner_result):
                        label = (
                            f"[Input from '{inner_name}' — the card at '{pred.name}' "
                            f"showed only the first {n} of {len(inner_result)} chars]"
                        )
                    elif pred.answer_source == "deadline":
                        # Nobody answered and the default applied: not approved.
                        label = f"[Input from '{inner_name}' — nobody answered '{pred.name}'; its default applied]"
                    else:
                        label = f"[Approved input from '{inner_name}' (approved at '{pred.name}')]"
                    parts.append(f"{label}: {inner_result}")
            if pred.result:
                parts.append(f"[Result from '{pred.name}']: {pred.result}")

        context = "\n\n".join(parts)
        instructions = node.instructions or ""

        if context:
            return f"## Context from prior steps\n\n{context}\n\n## Instructions\n\n{instructions}"
        return instructions

    async def _cancel_node(self, node: DAGNode) -> None:
        """Cancel the underlying primitive for a node."""
        # A subtask an earlier launch of this node could not stop is its work too.
        leftover = self._unstopped_subtasks.pop(node.id, None)
        if leftover is not None:
            await self._abandon_subtask(leftover)
        if node.node_type in _SUBTASK_BACKED and node.subtask_id and self._subtask_mgr:
            try:
                subtask = await self._subtask_mgr.get(node.subtask_id)
                if subtask and subtask.status in ("pending", "running"):
                    await self._subtask_mgr.cancel(node.subtask_id)
            except Exception:
                logger.debug("Could not cancel subtask %s", node.subtask_id)

        elif node.node_type == "check" and node.check_name and self._dynamic_loader:
            try:
                await self._dynamic_loader.manage_check(
                    action="disable", name=node.check_name
                )
            except Exception:
                logger.debug("Could not disable check %s", node.check_name)

    async def _check_dag_completion(self, dag: ExecutionDAG) -> None:
        """Check if all nodes are terminal and set final DAG status.

        F066.1: a fix node that never fires (because its parent reached
        a non-failed terminal state) would otherwise sit in 'pending'
        forever, keeping the DAG running. Auto-complete idle fix nodes
        when their parent terminates without ever failing.
        """
        # Sweep pending fix nodes whose parent reached a non-failed terminal.
        node_by_name = {n.name: n for n in dag.nodes}
        for n in dag.nodes:
            if n.node_type != "fix" or n.status != "pending":
                continue
            parent = node_by_name.get(n.parent_node or "")
            if parent is None:
                continue
            if parent.status in ("completed", "skipped", "cancelled"):
                n.status = "completed"
                n.result = (
                    f"Fix-stage not fired — parent '{parent.name}' "
                    f"reached terminal '{parent.status}' without failure."
                )
                await self._store.update_node(
                    n.id, status="completed", result=n.result,
                )

        statuses = {n.status for n in dag.nodes}

        # If any nodes are still non-terminal, DAG is not done
        non_terminal = statuses - _TERMINAL
        if non_terminal:
            return

        # All nodes are terminal — determine final status.
        # Audit DG-1 (2026-06-09): use _RESOLVED ({completed, skipped}) for the
        # success branch, not "completed" only. A DAG that finished via the
        # skip_and_continue success path (some nodes 'skipped', rest
        # 'completed') previously fell through every branch to the "All nodes
        # blocked" failure case and was finalized 'failed' despite succeeding.
        if all(n.status in _RESOLVED for n in dag.nodes):
            skipped = sum(1 for n in dag.nodes if n.status == "skipped")
            summary = (
                "All nodes completed successfully"
                if not skipped
                else f"All nodes resolved ({skipped} skipped via skip_and_continue)"
            )
            await self._finalize(dag, "completed", summary)
        elif any(n.status == "failed" for n in dag.nodes):
            # Harness Phase 3 §3.12: a DAG whose only failures are answered
            # approvals STOPPED — presentation only; the row stays 'failed'.
            if stopped_at_approval(dag.nodes):
                summary = stopped_summary(dag.nodes)
            else:
                failed_names = [n.name for n in dag.nodes if n.status == "failed"]
                summary = f"Failed nodes: {', '.join(failed_names)}"
            await self._finalize(dag, "failed", summary)
        elif any(n.status == "cancelled" for n in dag.nodes):
            # No node failed and something outside cancel_dag cancelled one:
            # the record names the harness and claims no cause.
            harness = cancel_provenance.record("harness", "a node was cancelled")
            await self._finalize(
                dag, "cancelled", "DAG was cancelled",
                postmortem=cancel_provenance.dag_postmortem(harness),
            )
        else:
            # All blocked — still mark as failed
            await self._finalize(dag, "failed", "All nodes blocked")

    async def _finalize(
        self, dag: ExecutionDAG, status: str, summary: str, *, postmortem: dict | None = None
    ) -> None:
        """The terminal DAG write, conditional on the rows (§3.3): a retry or an
        answer that landed after this tick loaded its copy wins, and the next
        tick decides again from fresh rows."""
        if not await self._store.finalize_dag(dag.id, status, summary, postmortem=postmortem):
            logger.info(
                "DAG %s not finalized as %s: its rows changed after this tick's load",
                dag.id, status,
            )

    async def _handle_budget_exceeded(self, dag: ExecutionDAG) -> bool:
        """Cancel pending/ready nodes when budget is exceeded.

        Returns True when enforcement took over the DAG's fate (so the caller
        should stop advancing it this tick), False when it declined because
        there was nothing left to curtail (so normal completion must still
        run — otherwise the DAG would sit 'running' forever, never reaching
        _check_dag_completion).

        F087 (@codex P2 on 1bfe1fa): when the overage curtailed NOTHING — no
        node was cancellable and none is still running — this must not force a
        terminal status of its own. Enforcement exists to stop future work, and
        a DAG whose nodes all finished has no future work to stop; labelling it
        'partial' would claim work was skipped when none was. Falling through
        to _check_dag_completion instead also makes the DAG's final status
        independent of WHEN token accounting landed, which is the actual
        inconsistency codex identified: a transient accounting failure that
        recovers in the pre-delivery sweep now yields exactly the same status
        as accounting that succeeded a tick earlier. The overage is not lost —
        it is logged, and the delivery template renders `Tokens: used/budget`
        whenever a budget is set.

        `cancelled_any` had been computed and never read since F038 (a standing
        ruff F841); it is the signal this branch needed all along.

        @codex P2 on 2e27143: "did enforcement curtail anything" is a property
        of the DAG's HISTORY, not of this tick. An over-budget wave with both
        running work and pending successors cancels the successors on tick 1
        and returns to let the running nodes finish; on tick 2 there is nothing
        left to cancel, so a tick-local `cancelled_any` would decline and let
        the DAG be labelled 'cancelled' rather than 'partial' — even though
        enforcement genuinely did curtail work. Nodes already cancelled with
        the budget marker are therefore counted as prior curtailment.
        """
        cancelled_any = any(
            node.status == "cancelled"
            and (node.error or "").startswith(_BUDGET_CANCEL_ERROR)
            for node in dag.nodes
        )
        lost_any = False
        for node in dag.nodes:
            if node.status in ("pending", "ready", "awaiting_check", "awaiting_input"):
                # Conditional (§3.3); awaiting_input (Harness Phase 3) is future
                # work the budget stops — its card closes with it.
                if await self._cancel_one(node, _BUDGET_CANCEL_ERROR):
                    cancelled_any = True
                else:
                    lost_any = True
        # A cancel that lost means that node moved after this tick's load (a
        # tap completed an approval, a retry reset a node): decide the DAG's
        # status from the rows, not from the copy that lost.
        nodes = dag.nodes
        if lost_any:
            fresh = await self._store.get_dag(dag.id)
            if fresh is not None:
                nodes = fresh.nodes

        # If there are still running nodes, let them finish
        has_running = any(n.status == "running" for n in nodes)
        if not cancelled_any and not has_running:
            logger.warning(
                "DAG %s finished over budget (%s/%s) but nothing was left to "
                "curtail — leaving the final status to normal completion",
                dag.id, dag.tokens_consumed, dag.token_budget,
            )
            return False
        if not has_running:
            # Determine final status
            has_completed = any(n.status == "completed" for n in nodes)
            if has_completed:
                await self._finalize(
                    dag, "partial", "Token budget exceeded, partial completion"
                )
            else:
                await self._finalize(
                    dag, "failed", "Token budget exceeded before any nodes completed"
                )
        return True
