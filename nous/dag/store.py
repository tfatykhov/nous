"""F038: DAG Store — CRUD operations for execution DAGs."""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import String, and_, cast, exists, func, or_, select, update
from sqlalchemy import true as sa_true
from sqlalchemy.orm import aliased, selectinload

from nous import worker_options
from nous.brain import intentions
from nous.brain.intentions import IntentionSpec
from nous.config import Settings
from nous.dag.schemas import (
    PR_WAIT_POLL_FLOOR_SECONDS,
    PREDECESSOR_EDGE_TYPES,
    SELF_COMPLETION_REFUSED,
    DAGCreateRequest,
    DAGNodeSpec,
    DAGNodeType,
    LineageShellCheckRefused,
    effective_poll_interval,
    lineage_refuses_check,
    lineage_shell_check_message,
    self_completion_blocked,
)
from nous.storage.database import Database
from nous.storage.models import DAGEdge, DAGNode, DynamicCheckModel, ExecutionDAG, Intention, IntentionProposal, Subtask

logger = logging.getLogger(__name__)

MAX_ACTIVE_DAGS = 5

# The delivery sweep's domain. Every delivery write is fenced on this set plus
# `delivered_at IS NULL`, because retry_node/cancel_dag do NOT take the
# orchestrator lock and can reactivate a DAG while deliver() is awaiting
# Telegram or a 120s summary turn (@codex P1 on fa988e7).
_TERMINAL_DAG_STATUSES = ("completed", "failed", "partial", "cancelled")

# Harness Phase 3 §3.3. LIVE: DAGs the tick advances. TERMINAL: the delivery
# sweep's domain, as a set for transition_node's dag_statuses.
LIVE_DAG_STATUSES: frozenset[str] = frozenset({"pending", "running"})
TERMINAL_DAG_STATUSES: frozenset[str] = frozenset(_TERMINAL_DAG_STATUSES)
# A node that will not change again on its own. finalize_dag refuses while any
# node is outside this set; the orchestrator's completion check uses the same.
TERMINAL_NODE_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "blocked", "cancelled", "skipped"}
)

# codex P2 round 4: every non-active DAGNode status, i.e. every status a
# check-type node can leave its heartbeat check leaked behind on. Broader
# than just "completed"/"failed" (the two _finalize_awaiting_check_node
# outcomes) so the reconciliation sweep also catches _cancel_node's
# DAG-cancellation path and skip_and_continue's fix-stage path for free.
_TERMINAL_CHECK_NODE_STATUSES = ("completed", "failed", "cancelled", "skipped")

# codex P2 (FINDING 3): `find_dags_by_id_prefix` below matches this prefix
# against `id::text` via SQL LIKE, where `%`/`_` are wildcards. Neither
# character (nor anything but hex digits and hyphens) can appear in a real
# UUID's string form, so validating against this pattern BEFORE the query
# rejects both metacharacters outright — simpler and safer than escaping
# them and passing an `escape=` clause through to `.like()`.
_DAG_ID_PREFIX_RE = re.compile(r"^[0-9a-fA-F-]{1,36}$")


_WORK_NODE_STATUSES = ("ready", "running", "awaiting_check")
_RESOLVED_NODE_STATUSES = ("completed", "skipped")


def parked_clause():
    """Harness Phase 3 §3.11 — SQL predicate over ExecutionDAG: the DAG is PARKED.

    It has an awaiting_input node and no work: no node ready / running /
    awaiting_check, and no pending non-fix node whose predecessors (along
    PREDECESSOR_EDGE_TYPES) are all completed or skipped — such a node is a
    sibling about to launch, or one a frame cap or a full pool deferred
    (_defer_node returns it to pending), and it is work. The ONE definition
    of parked: create() and count_active() both use it.

    It deliberately differs from the dispatch gate's "working"
    (orchestrator._is_working: ready/running only). Admission asks whether a
    DAG waits on nothing but a person, so a DAG polling a check is not parked;
    the gate asks whether a DAG holds a subtask-queue slot, which a DAG
    polling a check does not.
    """
    waiting = aliased(DAGNode)
    busy = aliased(DAGNode)
    pending = aliased(DAGNode)
    pred = aliased(DAGNode)
    # Correlation is explicit rather than left to auto-correlation: each outer
    # EXISTS belongs to the enclosing SELECT over ExecutionDAG, and the inner
    # one to the `pending` row of has_dispatchable.
    has_waiting = (
        exists()
        .where(waiting.dag_id == ExecutionDAG.id, waiting.status == "awaiting_input")
        .correlate(ExecutionDAG)
    )
    has_busy = (
        exists()
        .where(busy.dag_id == ExecutionDAG.id, busy.status.in_(_WORK_NODE_STATUSES))
        .correlate(ExecutionDAG)
    )
    unresolved_pred = (
        exists()
        .where(
            DAGEdge.to_node_id == pending.id,
            DAGEdge.edge_type.in_(sorted(PREDECESSOR_EDGE_TYPES)),
            pred.id == DAGEdge.from_node_id,
            pred.status.not_in(_RESOLVED_NODE_STATUSES),
        )
        .correlate(pending)
    )
    has_dispatchable = (
        exists()
        .where(
            pending.dag_id == ExecutionDAG.id,
            pending.status == "pending",
            pending.node_type != "fix",
            ~unresolved_pred,
        )
        .correlate(ExecutionDAG)
    )
    return and_(has_waiting, ~has_busy, ~has_dispatchable)


def open_approval_clause():
    """Harness Phase 3 §3.11 — SQL predicate over ExecutionDAG: the DAG has an
    approval node that is not terminal, i.e. it is parked or can still park.
    The parked cap reserves its slot from admission on."""
    node = aliased(DAGNode)
    return (
        exists()
        .where(
            node.dag_id == ExecutionDAG.id,
            or_(node.node_type == "approval", node.status == "awaiting_input"),
            node.status.not_in(sorted(TERMINAL_NODE_STATUSES)),
        )
        .correlate(ExecutionDAG)
    )


# The orchestrator builds a DAG check's name from this prefix
# (``dag-<dag id prefix>-<node name>``) and creates the check before its node
# records the name. The prefix covers that window; it errs towards "no Revert"
# for a standalone check somebody named that way.
DAG_CHECK_NAME_PREFIX = "dag-"


def dag_check_nodes(agent_id: str):
    """SELECT of the check-type nodes in ``agent_id``'s DAGs that own a
    heartbeat check (``check_name``). The ONE query for a DAG-managed check:
    the leaked-check sweep and the compensation snapshot gate
    (``SnapshotStore.is_dag_managed_check``) both build on it; the gate also
    goes by ``DAG_CHECK_NAME_PREFIX``, before a node has recorded its check."""
    return (
        select(DAGNode)
        .join(ExecutionDAG, DAGNode.dag_id == ExecutionDAG.id)
        .where(ExecutionDAG.agent_id == agent_id)
        .where(DAGNode.node_type == "check")
        .where(DAGNode.check_name.is_not(None))
    )


class DAGStore:
    """CRUD operations for DAG orchestration."""

    def __init__(self, database: Database, agent_id: str, settings: Settings) -> None:
        self._db = database
        self._agent_id = agent_id
        self._settings = settings

    def resolve_node_timeouts(
        self, specs: Sequence[DAGNodeSpec]
    ) -> tuple[list[tuple[int, int | None]], list[str], list[str]]:
        """Resolve each node's (timeout_seconds, stall_timeout_seconds) as create() stores them.

        Pure: reads Settings only, so dag_create can report these problems
        alongside the schema's own. Returns the values in ``specs`` order,
        every problem (a node create() refuses), and notes (a value changed
        that the caller should be told about).
        """
        resolved: list[tuple[int, int | None]] = []
        problems: list[str] = []
        notes: list[str] = []
        max_timeout = self._settings.dag_node_max_timeout
        for spec in specs:
            resolved_timeout = min(
                spec.timeout_seconds if spec.timeout_seconds is not None else self._settings.dag_node_default_timeout,
                max_timeout,
            )
            wait_kind = spec.wait_for.kind if spec.wait_for is not None else None
            interval = effective_poll_interval(wait_kind, spec.completion_check_interval)
            if wait_kind == "pr":
                asked = spec.completion_check_interval
                if asked is not None and asked < PR_WAIT_POLL_FLOOR_SECONDS:
                    notes.append(
                        f"node '{spec.name}': poll interval raised from {asked} to {PR_WAIT_POLL_FLOOR_SECONDS} s "
                        "(a pr wait polls GitHub at most once a minute)"
                    )
                if spec.wait_for.repo is None and not (getattr(self._settings, "github_default_repo", "") or ""):
                    problems.append(f"node '{spec.name}': pr wait needs repo (no NOUS_GITHUB_DEFAULT_REPO is set)")
            # A check or wait node's timeout covers its polls: max_check_attempts
            # polls one interval apart, plus one interval. Before the stall
            # block, which compares against the resolved timeout.
            if spec.type in (DAGNodeType.check, DAGNodeType.wait) and spec.max_check_attempts and interval:
                needed = interval * (spec.max_check_attempts + 1)
                if needed > max_timeout:
                    problems.append(
                        f"node '{spec.name}': {spec.max_check_attempts} polls every {interval} s need a timeout of "
                        f"{needed} s, above NOUS_DAG_NODE_MAX_TIMEOUT={max_timeout}; lower max_check_attempts or "
                        "completion_check_interval"
                    )
                elif resolved_timeout < needed:
                    notes.append(
                        f"node '{spec.name}': timeout_seconds raised from {resolved_timeout} to {needed} so "
                        f"{spec.max_check_attempts} polls every {interval} s fit"
                    )
                    resolved_timeout = needed
            resolved_stall: int | None
            if spec.type in (DAGNodeType.approval, DAGNodeType.wait):
                # Harness Phase 3 §3.1: an approval node never runs, so no
                # stall timeout applies. timeout_seconds keeps its resolved
                # default above — the column is NOT NULL, and nothing reads
                # it for an approval node. A wait node runs nothing either:
                # its own timeout bounds it (orchestrator._poll_wait_nodes).
                resolved_stall = None
            elif spec.stall_timeout_seconds == 0:
                # F064.1: explicitly disabled per-node — no inheritance, no check.
                resolved_stall = 0
            elif spec.stall_timeout_seconds is None:
                # Per-node unset → inherits the global default at runtime
                # (orchestrator._effective_stall_timeout), so None is stored.
                # When that default exceeds this node's wall-clock timeout it
                # could never fire before the reap, so it is stored as 0
                # (disabled) instead: the same behaviour, said out loud, and
                # not a reason to refuse the DAG.
                resolved_stall = None
                if self._settings.dag_stall_detection_enabled:
                    inherited = self._settings.dag_node_default_stall_timeout
                    if inherited > 0 and inherited > resolved_timeout:
                        resolved_stall = 0
                        notes.append(
                            f"node '{spec.name}': the inherited stall_timeout={inherited} exceeds its "
                            f"wall-clock timeout {resolved_timeout}, so stall detection is disabled for it "
                            "(set stall_timeout_seconds below timeout_seconds to keep it)"
                        )
            else:
                # Clamp to NOUS_DAG_NODE_MAX_STALL_TIMEOUT, then require
                # stall <= resolved timeout: an explicit value that could never
                # fire is the caller's mistake, so it is refused.
                resolved_stall = min(spec.stall_timeout_seconds, self._settings.dag_node_max_stall_timeout)
                if resolved_stall > resolved_timeout:
                    problems.append(
                        f"Node '{spec.name}': stall_timeout_seconds="
                        f"{spec.stall_timeout_seconds} exceeds effective "
                        f"wall-clock timeout {resolved_timeout} — stall "
                        "would never fire (silent dead config). Reduce "
                        "stall_timeout_seconds or raise timeout_seconds."
                    )
            resolved.append((resolved_timeout, resolved_stall))
        return resolved, problems, notes

    async def create(self, request: DAGCreateRequest, intention: IntentionSpec | None = None) -> ExecutionDAG:
        """Create a DAG with nodes and edges from a validated request.

        Wave-0 nodes are set to 'ready' status; all others start 'pending'.
        Raises ValueError if the active DAG limit is reached.

        With ``intention``, the DAG's ``brain.intentions`` row is written in this
        transaction (F099 I1). Its nodes get the lineage at launch, from the
        orchestrator.
        """
        resolved, problems, notes = self.resolve_node_timeouts(request.nodes)
        node_options, option_problems = worker_options.resolve_nodes(request.nodes, self._settings)
        problems = problems + option_problems
        if problems:
            raise ValueError("\n".join(problems))
        for note in notes:
            logger.info("DAG '%s': %s", request.name, note)

        async with self._db.session() as session:
            live = (
                select(func.count())
                .select_from(ExecutionDAG)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(ExecutionDAG.status.in_(sorted(LIVE_DAG_STATUSES)))
            )
            parked = parked_clause()
            # Harness Phase 3 §3.11: a parked DAG does no work, so it does not
            # count against MAX_ACTIVE_DAGS.
            active_count = await session.scalar(live.where(~parked))
            if active_count >= MAX_ACTIVE_DAGS:
                raise ValueError(
                    f"Active DAG limit reached ({MAX_ACTIVE_DAGS}). "
                    "Cancel or complete existing DAGs first."
                )
            # ...but parked DAGs are bounded on their own, and only a request
            # that could add one is refused, so a backlog of unanswered
            # questions never blocks ordinary work. The cap counts every live
            # DAG with an unanswered approval node — parked now, or still
            # running the steps before its question — so a slot is reserved
            # at admission: counting only DAGs parked NOW admitted several
            # still-drafting DAGs under the cap that all parked later.
            if any(spec.type == DAGNodeType.approval for spec in request.nodes):
                asking = await session.scalar(live.where(open_approval_clause()))
                if asking >= self._settings.dag_max_parked_dags:
                    raise ValueError(
                        f"{asking} DAGs are waiting on, or will ask for, your answers "
                        f"(limit NOUS_DAG_MAX_PARKED_DAGS={self._settings.dag_max_parked_dags}); "
                        "answer or cancel some first."
                    )

            # F099 I1: resolved before any row, so a closed root refuses cleanly.
            prepared = (
                await intentions.prepare_intention(session, self._agent_id, intention)
                if intention is not None
                else None
            )
            # Typed waits for lineage DAGs: refused before any row is added.
            if prepared is not None and intentions.stamp_is_internal(prepared.stamp):
                if self_completion_blocked() and any(
                    spec.type == DAGNodeType.check and not (spec.completion_check or "").strip()
                    for spec in request.nodes
                ):
                    raise LineageShellCheckRefused(SELF_COMPLETION_REFUSED)
                refused = [spec.name for spec in request.nodes if lineage_refuses_check(spec.completion_check)]
                if refused:
                    raise LineageShellCheckRefused(lineage_shell_check_message(refused))

            # Compute wave assignments
            waves = request.compute_waves()

            # Create DAG
            dag = ExecutionDAG(
                agent_id=self._agent_id,
                name=request.name,
                description=request.description,
                source=request.source,
                original_request=request.original_request,
                token_budget=request.token_budget,
                # F064.2: per-DAG per-frame-type concurrency caps. NULL when
                # the request omits the field — fully backward compatible.
                max_concurrent_by_frame_type=request.max_concurrent_by_frame_type,
                origin_channel=request.origin_channel,
                origin_session_id=request.origin_session_id,
                schedule_id=request.schedule_id,
            )
            session.add(dag)
            await session.flush()  # Get dag.id
            if prepared is not None:
                await intentions.insert_prepared(
                    session, self._agent_id, prepared, source_kind=intentions.SOURCE_DAG, source_id=dag.id
                )

            # Create nodes
            node_map: dict[str, DAGNode] = {}
            for spec, (resolved_timeout, resolved_stall), options in zip(
                request.nodes, resolved, node_options, strict=True
            ):
                wave = waves.get(spec.name, 0)
                # F066.1: fix nodes stay in 'pending' regardless of wave —
                # they only activate when their parent transitions to 'failed'
                # via _try_fix_failed_nodes. Without this guard, a wave-0
                # fix node would be promoted to 'ready' here and dispatched
                # by start_dag's wave_zero loop, hitting the silent
                # fallthrough in _launch_node.
                if spec.type.value == "fix":
                    initial_status = "pending"
                elif wave == 0:
                    initial_status = "ready"
                else:
                    initial_status = "pending"
                wait_kind = spec.wait_for.kind if spec.wait_for is not None else None
                approval_spec = None
                if spec.type == DAGNodeType.approval:
                    approval_spec = {
                        "options": [o.model_dump() for o in spec.options or []],
                        "default_option": spec.default_option,
                        "recommended_option": spec.recommended_option,
                        "answer_timeout_seconds": min(
                            spec.answer_timeout_seconds
                            or self._settings.dag_approval_default_wait_seconds,
                            self._settings.dag_approval_max_wait_seconds,
                        ),
                    }
                node = DAGNode(
                    dag_id=dag.id,
                    name=spec.name,
                    description=spec.description,
                    node_type=spec.type.value,
                    wave=wave,
                    status=initial_status,
                    instructions=spec.instructions or None,
                    tools=spec.tools,
                    worker_options=options.stored(),
                    frame_type=spec.frame_type,
                    model=spec.model,
                    timeout_seconds=resolved_timeout,
                    completion_condition=spec.completion_condition,
                    completion_check=spec.completion_check,
                    completion_check_interval=effective_poll_interval(wait_kind, spec.completion_check_interval),
                    max_check_attempts=spec.max_check_attempts,
                    stall_timeout_seconds=resolved_stall,
                    # F066.1 — fix-stage columns.
                    parent_node=spec.parent_node,
                    fix_actions=spec.fix_actions,
                    max_fix_attempts=spec.max_fix_attempts,
                    expected_modes=list(spec.expected_modes),
                    approval_spec=approval_spec,
                    undoable=spec.undoable,
                    wait_for=spec.wait_for.model_dump(exclude_none=True) if spec.wait_for is not None else None,
                )
                session.add(node)
                node_map[spec.name] = node

            await session.flush()  # Get node IDs

            # Create edges
            for edge_spec in request.edges:
                edge = DAGEdge(
                    dag_id=dag.id,
                    from_node_id=node_map[edge_spec.from_node].id,
                    to_node_id=node_map[edge_spec.to_node].id,
                    edge_type=edge_spec.edge_type,
                )
                session.add(edge)

            await session.commit()

            # Re-fetch with eager loading to avoid DetachedInstanceError
            result = await session.execute(
                select(ExecutionDAG)
                .where(ExecutionDAG.id == dag.id)
                .options(
                    selectinload(ExecutionDAG.nodes),
                    selectinload(ExecutionDAG.edges),
                )
            )
            dag = result.scalar_one()

            logger.info(
                "Created DAG %s (%s) with %d nodes, %d edges",
                dag.id, dag.name, len(dag.nodes), len(dag.edges),
            )
            return dag

    async def intention_lineage(self, dag_id: UUID) -> dict[str, str] | None:
        """F099 I3: the lineage stamp of the DAG's intention, for its node launches.

        None when the DAG has no intention (created with the flag off, or
        before F099). A database error raises: the caller defers the launch
        rather than run the node unstamped.
        """
        async with self._db.session() as session:
            return await intentions.lineage_for_source(session, self._agent_id, intentions.SOURCE_DAG, dag_id)

    async def intention_wake_policy(self, dag_id: UUID) -> str | None:
        """F099 D7: the wake policy recorded for the DAG's intention, for dag_create's receipt."""
        async with self._db.session() as session:
            return await intentions.wake_policy_for_source(session, self._agent_id, intentions.SOURCE_DAG, dag_id)

    async def get_dag(self, dag_id: UUID) -> ExecutionDAG | None:
        """Fetch a DAG with eager-loaded nodes and edges."""
        async with self._db.session() as session:
            result = await session.execute(
                select(ExecutionDAG)
                .where(ExecutionDAG.id == dag_id)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .options(
                    selectinload(ExecutionDAG.nodes),
                    selectinload(ExecutionDAG.edges),
                )
            )
            return result.scalar_one_or_none()

    async def get_active_dags(self) -> list[ExecutionDAG]:
        """Get all pending and running DAGs."""
        async with self._db.session() as session:
            result = await session.execute(
                select(ExecutionDAG)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(ExecutionDAG.status.in_(["pending", "running"]))
                .options(
                    selectinload(ExecutionDAG.nodes),
                    selectinload(ExecutionDAG.edges),
                )
                .order_by(ExecutionDAG.created_at.asc())
            )
            return list(result.scalars().all())

    async def get_recent_finished_dags(self, limit: int = 20) -> list[ExecutionDAG]:
        """codex P2 on F090.3: `get_recent_dags` orders by `created_at` and
        applies LIMIT before any status filter. `dag_manage action=recent`
        then filtered to finished status in Python — so a DAG that finishes
        AFTER `limit` newer DAGs were created dropped off the created_at
        top-`limit` entirely and was invisible, no matter how recently it
        finished. Long-running DAGs are exactly the ones likely to have
        newer DAGs created while they're still running, so the bug hit
        `recent`'s primary use case (discovering a finished long-running
        DAG). Filters to `_TERMINAL_DAG_STATUSES` and orders by
        `completed_at` in SQL instead, so the limit applies to the
        population the caller actually wants.

        `completed_at` NULLs sort last: every live path to a terminal status
        goes through `update_dag_status`, which stamps `completed_at` in the
        same write whenever `status` moves to one of `_TERMINAL_DAG_STATUSES`
        — a terminal row with a NULL `completed_at` should not exist today.
        Still explicit rather than relying on that invariant never breaking:
        Postgres' DESC default is NULLS FIRST, which would otherwise rank
        such a row as "most recent" instead of the ambiguous case it is.

        Only `nodes` is eager-loaded — the `recent` handler counts nodes but
        never touches `edges`.
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(ExecutionDAG)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(ExecutionDAG.status.in_(_TERMINAL_DAG_STATUSES))
                .options(selectinload(ExecutionDAG.nodes))
                .order_by(ExecutionDAG.completed_at.desc().nulls_last())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def find_dags_by_id_prefix(
        self, prefix: str, limit: int = 10
    ) -> list[ExecutionDAG]:
        """codex P2 (FINDING 3): `_resolve_dag`'s old fallback scanned
        `get_active_dags()` then a `get_recent_dags(limit=20)` window — a
        prefix lookup for a finished DAG outside that created_at-bounded
        window (exactly the DAG a user is likely to ask about right after
        an F087 delivery notification announces it) silently returned "not
        found". A prefix is a targeted point-lookup, not a recency query:
        this is a single agent-scoped SQL match across every status and
        age instead.

        Invalid input (anything outside `_DAG_ID_PREFIX_RE`) returns an
        empty list rather than querying — most importantly this rejects
        `%`/`_` before they ever reach `LIKE`, where they are wildcards.

        `limit=10`, not the 2 that would suffice to merely detect
        ambiguity: the caller's `ValueError` lists the matches by id, and a
        human resolving a collision benefits from seeing more than the
        bare minimum. Real prefix collisions at the 8+ hex-char lengths
        this is used with are rare enough that 10 effectively means "all
        of them" without risking an unbounded query on a pathological
        (e.g. single-character) prefix.

        codex P2 (FINDING 7): `_DAG_ID_PREFIX_RE` legitimately admits
        `A`-`F` — case-insensitively-typed hex is still valid UUID
        content — but Postgres renders `id::text` lowercase and `LIKE` is
        case-sensitive there (verified directly: `'2CDE...'::uuid::text
        LIKE '2CDE%'` is `false`, `LIKE lower('2CDE') || '%'` is `true`),
        so an uppercase or mixed-case prefix validated and then matched
        nothing. Not a regression this method introduced — the
        pre-FINDING-3 `str(d.id).startswith(dag_id_str)` had the identical
        failure, since Python's `str(UUID)` is lowercase too — but the
        validator now explicitly documents `A`-`F` as legal input, which
        makes accepting-then-never-matching a worse contract than the old
        code's silent one. Normalized here, not at the call site: a
        caller should not have to know Postgres's rendering to use this
        correctly.
        """
        if not _DAG_ID_PREFIX_RE.fullmatch(prefix):
            return []
        prefix = prefix.lower()
        async with self._db.session() as session:
            result = await session.execute(
                select(ExecutionDAG)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(cast(ExecutionDAG.id, String).like(f"{prefix}%"))
                .options(selectinload(ExecutionDAG.nodes))
                .order_by(ExecutionDAG.created_at.desc())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def count_active(self) -> int:
        """Count live DAGs that are working — parked DAGs excluded (§3.11)."""
        return await self._count_live(parked=False)

    async def count_parked(self) -> int:
        """Count live DAGs waiting only on an approval answer (§3.11)."""
        return await self._count_live(parked=True)

    async def _count_live(self, *, parked: bool) -> int:
        clause = parked_clause()
        async with self._db.session() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(ExecutionDAG)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(ExecutionDAG.status.in_(sorted(LIVE_DAG_STATUSES)))
                .where(clause if parked else ~clause)
            )
            return count or 0

    async def update_dag_status(
        self,
        dag_id: UUID,
        status: str,
        result_summary: str | None = None,
        postmortem: dict | None = None,
    ) -> None:
        """Update DAG status with automatic timestamp management."""
        async with self._db.session() as session:
            values: dict = {"status": status}

            if status == "running":
                values["started_at"] = datetime.now(UTC)
            elif status in ("completed", "failed", "cancelled", "partial"):
                values["completed_at"] = datetime.now(UTC)

            if result_summary is not None:
                values["result_summary"] = result_summary
            if postmortem is not None:
                values["postmortem"] = postmortem

            await session.execute(
                update(ExecutionDAG)
                .where(ExecutionDAG.id == dag_id)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .values(**values)
            )
            await session.commit()

    async def finalize_dag(
        self, dag_id: UUID, status: str, result_summary: str, *, postmortem: dict | None = None
    ) -> bool:
        """Terminal DAG write decided from a tick's snapshot, conditional on the
        rows: the DAG is still live and none of its nodes is non-terminal.
        ``postmortem`` (a cancellation record) is written with it when given.

        The tick decides "every node is terminal" from the copy it loaded, and
        retry_node / answer_node / cancel_dag do not take its lock. A retry that
        lands after the load resets nodes to pending; a blind write would then
        end the DAG 'failed' over pending nodes that nothing advances again.
        Refused, the next tick re-derives the outcome from fresh rows.
        """
        open_node = (
            select(DAGNode.id)
            .where(DAGNode.dag_id == dag_id)
            .where(DAGNode.status.not_in(sorted(TERMINAL_NODE_STATUSES)))
            .exists()
        )
        values: dict = {"status": status, "completed_at": datetime.now(UTC), "result_summary": result_summary}
        if postmortem is not None:
            values["postmortem"] = postmortem
        async with self._db.session() as session:
            result = await session.execute(
                update(ExecutionDAG)
                .where(ExecutionDAG.id == dag_id)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(ExecutionDAG.status.in_(sorted(LIVE_DAG_STATUSES)))
                .where(~open_node)
                .values(**values)
            )
            await session.commit()
            return result.rowcount == 1

    async def update_node(self, node_id: UUID, **kwargs: object) -> None:
        """Update any fields on a DAG node (agent-scoped)."""
        if not kwargs:
            return
        async with self._db.session() as session:
            await session.execute(
                update(DAGNode)
                .where(DAGNode.id == node_id)
                .where(
                    DAGNode.dag_id.in_(
                        select(ExecutionDAG.id).where(
                            ExecutionDAG.agent_id == self._agent_id
                        )
                    )
                )
                .values(**kwargs)
            )
            await session.commit()

    async def get_node_with_dag_status(self, node_id: UUID) -> tuple[DAGNode, str] | None:
        """One node plus its DAG's status, agent-scoped (Harness Phase 3)."""
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(DAGNode, ExecutionDAG.status)
                    .join(ExecutionDAG, ExecutionDAG.id == DAGNode.dag_id)
                    .where(DAGNode.id == node_id)
                    .where(ExecutionDAG.agent_id == self._agent_id)
                )
            ).first()
            return (row[0], row[1]) if row is not None else None

    async def park_worker(self, task: Subtask, tool: str) -> bool:
        """Publish the permission blocker and park the exact attempt together."""
        from nous.brain import continuation, permission_resume
        from nous.heart.result_inbox import permission_envelope, subtask_envelope

        settings, agent = self._settings, self._agent_id
        if not continuation.enabled(settings) or not settings.result_inbox_enabled:
            return False
        async with self._db.session() as session:
            parent = await session.scalar(select(Intention).where(
                Intention.agent_id == agent, Intention.source_kind == intentions.SOURCE_DAG,
                Intention.source_id == task.metadata_["dag_id"], Intention.state == "pending",
                Intention.wake_policy == intentions.WAKE_CONTINUE, Intention.authority == intentions.AUTHORITY_INTERNAL,
            ))
            if parent is None:
                return False
            prepared = await intentions.prepare_intention(
                session, agent, permission_resume.follow_up(parent.id, task.task, settings)
            )
            node = await session.scalar(select(DAGNode).join(ExecutionDAG).where(
                ExecutionDAG.agent_id == agent, ExecutionDAG.id == UUID(parent.source_id),
                ExecutionDAG.status.in_(LIVE_DAG_STATUSES), DAGNode.id == task.dag_node_id,
                DAGNode.subtask_id == task.id, DAGNode.node_type == "subtask", DAGNode.undoable.is_(False),
            ).with_for_update())
            if not node or node.status != "running":
                return True  # Another tick or cancellation won. Never overwrite it.
            if not node.tokens_counted:
                return True  # Retry accounting on the next tick.
            waiting = await session.scalar(select(func.count()).select_from(ExecutionDAG).where(
                ExecutionDAG.agent_id == agent, ExecutionDAG.status.in_(LIVE_DAG_STATUSES),
                ExecutionDAG.id != node.dag_id, open_approval_clause(),
            ))
            if waiting >= settings.dag_max_parked_dags:
                return False
            await intentions.insert_prepared(session, agent, prepared,
                                             source_kind=intentions.SOURCE_SUBTASK, source_id=task.id)
            limit = settings.result_inbox_body_max_chars
            env = permission_envelope(subtask_envelope(task, limit), task.id, tool, limit)
            result = await continuation.record_result(
                session, agent, intention_id=prepared.id, source_kind=intentions.SOURCE_SUBTASK, source_id=task.id,
                msg_type=env.msg_type, title=env.title, body=env.body, settings=settings,
            )
            if not result.inserted or result.reported:
                return False
            node.status = "awaiting_input"
            await session.commit()
            return True

    async def worker_wait_ended(self, task_id: UUID) -> bool:
        """A terminal child without a release means no usable approval came back."""
        async with self._db.session() as session:
            state = await session.scalar(select(Intention.state).where(
                Intention.agent_id == self._agent_id, Intention.source_kind == intentions.SOURCE_SUBTASK,
                Intention.source_id == str(task_id),
            ))
            return state in (None, "cancelled", "expired", "closed")

    async def launch_resume(self, node: DAGNode, subtasks, timeout, metadata, now) -> bool:
        """Keep the old attempt until the new queue entry and node transition can commit together."""
        from nous.brain.permission_resume import checkpoint, deadline_passed, goal_stopped

        async with self._db.session() as session:
            # Take the root first, in the same order as an ordinary subtask creation.
            proposal = await session.get(IntentionProposal, node.resume_proposal_id)
            if not proposal or proposal.agent_id != self._agent_id or proposal.state != "executed":
                raise ValueError("Missing confirmed permission receipt")
            await intentions._hold_open_root(session, self._agent_id, proposal.root_id)
            current = await session.scalar(select(DAGNode).join(ExecutionDAG).where(
                ExecutionDAG.agent_id == self._agent_id, ExecutionDAG.status.in_(LIVE_DAG_STATUSES),
                DAGNode.id == node.id, DAGNode.status.in_(("pending", "ready")),
                DAGNode.subtask_id == node.subtask_id, DAGNode.resume_proposal_id == node.resume_proposal_id,
            ).with_for_update())
            if current is None:
                return False
            old = await session.get(Subtask, current.subtask_id)
            stamp = metadata.get("intention") or {}
            if (not old or proposal.blocked_subtask_id != old.id or old.agent_id != self._agent_id
                    or stamp != (old.metadata_ or {}).get("intention")
                    or stamp.get("authority") != intentions.AUTHORITY_INTERNAL
                    or stamp.get("root_id") != str(proposal.root_id)):
                raise ValueError("Permission checkpoint no longer matches this step")
            if await session.scalar(select(or_(
                goal_stopped(self._agent_id, proposal.root_id, now),
                deadline_passed(self._agent_id, proposal.root_id, proposal.intention_id, now),
            ))):
                raise ValueError("The goal stopped or the deadline passed before this step could resume")
            brief, links = checkpoint(old, proposal)
            task = await subtasks.create(
                task=brief, frame_type=current.frame_type, model=current.model, timeout=timeout,
                metadata={"dag_id": str(current.dag_id), **metadata, **links}, dag_node_id=current.id, session=session,
            )
            current.status, current.subtask_id = "running", task.id
            current.started_at = current.last_activity_at = now
            current.resume_proposal_id = None
            current.tokens_counted = False
            await session.commit()
            node.subtask_id = task.id
            return True

    async def awaiting_input_nodes_in_terminal_dags(self, limit: int) -> list[DAGNode]:
        """Harness Phase 3 §3.7: awaiting_input nodes whose DAG has ended.

        The card-driven sweep cannot see one that has no card. A probe put a
        node there with conditional writes only: dag_statuses is a snapshot,
        so a concurrent retry plus a failed push can park a node in a DAG that
        turns terminal a moment later. Served by idx_dag_nodes_awaiting_input.
        """
        async with self._db.session() as session:
            rows = await session.execute(
                select(DAGNode)
                .join(ExecutionDAG, ExecutionDAG.id == DAGNode.dag_id)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(DAGNode.status == "awaiting_input")
                .where(ExecutionDAG.status.in_(sorted(TERMINAL_DAG_STATUSES)))
                .limit(limit)
            )
            return list(rows.scalars().all())

    async def transition_node(
        self,
        node_id: UUID,
        *,
        from_statuses: Collection[str],
        dag_statuses: Collection[str] | None = None,
        card: str | None = None,
        due_by: datetime | None = None,
        linked: bool | None = None,
        expected_deadline: datetime | None = None,
        expected_subtask_id: UUID | None = None,
        **values: object,
    ) -> bool:
        """Harness Phase 3 §3.3: one conditional node write.

        Applies ``values`` only while the node is still in one of
        ``from_statuses`` (and, when given, its DAG in one of ``dag_statuses``),
        agent-scoped like ``claim_and_add_node_tokens``. Returns whether it
        applied. Every write that can race another writer of the same row goes
        through here, so the row's own predicate — not a lock — decides the
        race, across processes. ``dag_statuses`` is a snapshot filter: the
        UPDATE takes no lock on the execution_dags row.

        ``card``: the node must be unlinked (the tap-before-link window) or
        linked to exactly this card — a card answers only its own attempt.
        ``due_by``: the node's deadline must have passed; decided in SQL,
        because SQLite returns stored timestamps naive and a Python comparison
        against an aware ``now`` raises TypeError.
        ``linked``: the node must be linked to a card (``True``) or to none
        (``False``) when the write lands — what a deadline may apply depends
        on the link, and the caller's copy of it may be stale.
        """
        dag_scope = select(ExecutionDAG.id).where(ExecutionDAG.agent_id == self._agent_id)
        if dag_statuses is not None:
            dag_scope = dag_scope.where(ExecutionDAG.status.in_(sorted(dag_statuses)))
        stmt = (
            update(DAGNode)
            .where(DAGNode.id == node_id)
            .where(DAGNode.status.in_(sorted(from_statuses)))
            .where(DAGNode.dag_id.in_(dag_scope))
            .values(**values)
        )
        if expected_subtask_id is not None:
            stmt = stmt.where(DAGNode.subtask_id == expected_subtask_id)
        if expected_deadline is not None:
            # A stale tick cannot approve a later attempt or override the deadline default.
            stmt = stmt.where(DAGNode.answer_deadline == expected_deadline, DAGNode.answer_deadline > func.now())
        if card is not None:
            stmt = stmt.where(or_(DAGNode.surface_id.is_(None), DAGNode.surface_id == card))
        if due_by is not None:
            stmt = stmt.where(DAGNode.answer_deadline <= due_by)
        if linked is not None:
            stmt = stmt.where(DAGNode.surface_id.is_not(None) if linked else DAGNode.surface_id.is_(None))
        async with self._db.session() as session:
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount == 1

    async def count_running_subtasks_by_frame_type(
        self, dag_id: UUID | None = None
    ) -> dict[str, int]:
        """F064.2: grouped count of IN-FLIGHT subtasks by frame_type.

        Returns a dict {frame_type: count} including the "_default" bucket for
        subtasks whose frame_type is NULL. Used by orchestrator dispatch gating
        to enforce per-frame caps without keeping in-memory state across ticks.

        @codex P1 on aa3c739: caps are configured PER-DAG
        (ExecutionDAG.max_concurrent_by_frame_type), so the count must also be
        per-DAG. Otherwise a concurrent DAG's subtasks consume budget that
        belongs to this DAG. When `dag_id` is set, the count joins through
        DAGNode → ExecutionDAG and restricts to subtasks linked to nodes in
        that DAG. When None (legacy path), counts agent-wide.

        Counts both `status='pending'` AND `status='running'` (@codex P1 on
        c3a4fed): SubtaskManager.create inserts in 'pending'; only the worker
        dequeue transitions to 'running'. Between dispatch and pickup a
        launched subtask is invisible to a 'running'-only count.

        Single grouped SELECT — mirrors heart/subtasks.py:293 count_by_status
        pattern (verified equivalent at codex review time).
        """
        async with self._db.session() as session:
            stmt = (
                select(Subtask.frame_type, func.count())
                .where(Subtask.agent_id == self._agent_id)
                .where(Subtask.status.in_(["pending", "running"]))
            )
            if dag_id is not None:
                # Scope to subtasks linked to nodes in THIS DAG via the
                # F061 PR-3 FK (subtask.dag_node_id → dag_nodes.id).
                stmt = (
                    stmt.join(DAGNode, Subtask.dag_node_id == DAGNode.id)
                    .where(DAGNode.dag_id == dag_id)
                )
            stmt = stmt.group_by(Subtask.frame_type)
            result = await session.execute(stmt)
            out: dict[str, int] = {}
            for frame, count in result.all():
                key = frame if frame is not None else "_default"
                out[key] = int(count)
            return out

    async def touch_node_activity(self, node_id: UUID) -> None:
        """F064.1: Mark a DAGNode as recently active.

        Called by runner._tool_loop on every iteration boundary (top-of-loop,
        before tool dispatch) and by orchestrator._launch_subtask_node at node
        launch. Fire-and-forget — the caller wraps under asyncio.shield so a
        wait_for timeout doesn't cancel an in-flight ping.

        A write failure is logged at DEBUG and swallowed. Stall scan treats
        NULL/stale last_activity_at as not-stalled (wall-clock is the fallback),
        so a dropped ping cannot manufacture a false stall.

        Single UPDATE keyed by primary key — write amplification is bounded
        per the partial index on (last_activity_at) WHERE status='running'.
        """
        try:
            async with self._db.session() as session:
                await session.execute(
                    update(DAGNode)
                    .where(DAGNode.id == node_id)
                    .values(last_activity_at=datetime.now(UTC))
                )
                await session.commit()
        except Exception:
            logger.debug("touch_node_activity failed for node %s", node_id, exc_info=True)

    async def update_dag_tokens(self, dag_id: UUID, tokens: int) -> None:
        """Increment tokens_consumed on a DAG."""
        async with self._db.session() as session:
            await session.execute(
                update(ExecutionDAG)
                .where(ExecutionDAG.id == dag_id)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .values(tokens_consumed=ExecutionDAG.tokens_consumed + tokens)
            )
            await session.commit()

    # ------------------------------------------------------------------
    # F087: durable result delivery
    # ------------------------------------------------------------------

    async def claim_and_add_node_tokens(
        self,
        node_id: UUID,
        dag_id: UUID,
        tokens: int,
        expected_subtask_id: UUID | None = None,
    ) -> bool:
        """F087: claim a node's tokens and roll them up, atomically.

        Flips ``tokens_counted`` false → true, records ``tokens_used``, and
        increments the DAG's ``tokens_consumed`` — all inside ONE transaction,
        and reports whether THIS call won the claim.

        @codex P2 on da5dc06: an earlier version committed the claim in its
        own transaction and only then added to the DAG total. A crash (or a
        failure on either later write) between the two left the node
        permanently marked counted with nothing ever added, and because the
        claim short-circuits every subsequent tick, the DAG total stayed
        silently low forever — which would in turn under-report against
        ``token_budget``. Both writes now commit or neither does.

        The claim is the WHERE clause rather than a read-then-write, so two
        concurrent ticks cannot both observe false and both add.

        @codex P2 on ad857d0: `expected_subtask_id` pins the claim to the
        ATTEMPT the caller actually read. Callers work from a `dag` snapshot,
        and `retry_node` can concurrently bank the old attempt, reset
        `tokens_counted`, and clear `subtask_id`. Without this clause a stale
        caller would re-claim the freshly reset flag using the OLD subtask's
        tokens — double-adding that attempt to the DAG total and leaving the
        flag true so the replacement attempt could never be counted. Pass None
        only when the caller has no attempt identity to pin (it then behaves
        as before).
        """
        async with self._db.session() as session:
            result = await session.execute(
                update(DAGNode)
                .where(DAGNode.id == node_id)
                .where(DAGNode.tokens_counted.is_(False))
                .where(
                    DAGNode.subtask_id == expected_subtask_id
                    if expected_subtask_id is not None
                    else sa_true()
                )
                .where(
                    DAGNode.dag_id.in_(
                        select(ExecutionDAG.id).where(
                            ExecutionDAG.agent_id == self._agent_id
                        )
                    )
                )
                # tokens_used ACCUMULATES rather than overwrites: a retried
                # node really did spend both attempts' tokens, and the DAG
                # total below accumulates the same way. Overwriting would make
                # the node disagree with the DAG it rolls up into.
                .values(
                    tokens_counted=True,
                    tokens_used=DAGNode.tokens_used + tokens,
                )
            )
            if result.rowcount == 0:
                # Already counted on an earlier tick — nothing to add, and
                # nothing to commit.
                await session.rollback()
                return False
            if tokens:
                await session.execute(
                    update(ExecutionDAG)
                    .where(ExecutionDAG.id == dag_id)
                    .where(ExecutionDAG.agent_id == self._agent_id)
                    .values(tokens_consumed=ExecutionDAG.tokens_consumed + tokens)
                )
            await session.commit()
            return True

    async def get_undelivered_terminal_dags(
        self, limit: int = 5
    ) -> list[ExecutionDAG]:
        """F087: DAGs that reached a terminal status but were never delivered.

        This is the sweep's work queue. Because it is a table rather than
        in-memory state, a process that dies between marking a DAG terminal
        and delivering its result picks the DAG back up on the next tick.

        Oldest first so a backlog drains in the order the DAGs finished.
        """
        async with self._db.session() as session:
            result = await session.execute(
                select(ExecutionDAG)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(ExecutionDAG.delivered_at.is_(None))
                .where(ExecutionDAG.status.in_(_TERMINAL_DAG_STATUSES))
                .options(
                    selectinload(ExecutionDAG.nodes),
                    selectinload(ExecutionDAG.edges),
                )
                .order_by(ExecutionDAG.completed_at.asc().nulls_last())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def get_terminal_dags_with_unclaimed_tokens(
        self, since: datetime, *, delivered_only: bool, limit: int = 5
    ) -> list[ExecutionDAG]:
        """#586: terminal DAGs with a finished subtask node whose tokens are unclaimed.

        A node's claim waits until its subtask's counters are final, and a run
        cancelled with its DAG reports its usage only when it unwinds — often
        after the DAG was delivered, which takes it out of every other sweep.
        ``since`` bounds the window on the DAG's ``completed_at``: no run
        reports later than its own timeout plus grace. ``delivered_only``
        leaves undelivered DAGs to the delivery sweep, which reconciles them
        itself. Newest first.
        """
        unclaimed = (
            select(DAGNode.id)
            .where(DAGNode.dag_id == ExecutionDAG.id)
            .where(DAGNode.subtask_id.is_not(None))
            .where(DAGNode.tokens_counted.is_(False))
            .where(DAGNode.status.in_(sorted(TERMINAL_NODE_STATUSES)))
        )
        query = (
            select(ExecutionDAG)
            .where(ExecutionDAG.agent_id == self._agent_id)
            .where(ExecutionDAG.status.in_(_TERMINAL_DAG_STATUSES))
            .where(ExecutionDAG.completed_at >= since)
            .where(unclaimed.exists())
        )
        if delivered_only:
            query = query.where(ExecutionDAG.delivered_at.is_not(None))
        async with self._db.session() as session:
            result = await session.execute(
                query.options(selectinload(ExecutionDAG.nodes)).order_by(ExecutionDAG.completed_at.desc()).limit(limit)
            )
            return list(result.scalars().all())

    async def get_terminal_check_nodes_with_enabled_heartbeat(
        self, limit: int = 20
    ) -> list[DAGNode]:
        """codex P2 round 4: check-type nodes that reached a terminal status
        but whose heartbeat check row is still enabled=True — the
        reconciliation sweep's work queue.

        _cancel_heartbeat_check / _cancel_node swallow manage_check(disable)
        failures with no retry, and skip_and_continue never calls it at all;
        once a node is terminal, _poll_awaiting_checks never looks at it
        again. Unlike F087's DAG delivery sweep this needs no delivered_at-
        style column: manage_check(disable) has no externally-visible side
        effect, so re-issuing it on an already-disabled check is a harmless
        no-op — the ``enabled == True`` predicate itself is what makes a
        node drop out of every future sweep the instant disable actually
        lands, with no separate "handled" flag to maintain.

        dynamic_checks carries a UNIQUE(agent_id, name) constraint (migration
        027), so the join cannot fan out duplicate rows per node.

        Oldest first so a backlog drains in the order nodes went terminal.
        ``limit`` bounds the per-tick query cost regardless of how much
        terminal-node history has accumulated.
        """
        async with self._db.session() as session:
            result = await session.execute(
                dag_check_nodes(self._agent_id)
                .join(
                    DynamicCheckModel,
                    DynamicCheckModel.name == DAGNode.check_name,
                )
                .where(DynamicCheckModel.agent_id == self._agent_id)
                .where(DAGNode.status.in_(_TERMINAL_CHECK_NODE_STATUSES))
                .where(DynamicCheckModel.enabled == sa_true())
                .order_by(DAGNode.completed_at.asc().nulls_last())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def mark_delivered(
        self, dag_id: UUID, generation: int, error: str | None = None
    ) -> bool:
        """F087: record that a DAG's result left the box.

        ``error`` is set only on give-up (attempts exhausted): the DAG is
        still marked delivered so the sweep stops retrying, but the reason
        stays on the row instead of disappearing.

        @codex P2 on da5dc06: a successful RETRY must also clear whatever
        ``bump_delivery_attempt`` wrote on the earlier failed attempts.
        Leaving it would produce a row that reports both a successful
        delivery and a delivery error, which contradicts this method's
        contract (error means gave-up) and misleads the dashboard.

        @codex P1 on fa988e7: fenced on the DAG still being terminal AND still
        undelivered. `retry_node` does not take the orchestrator lock, so it
        can reactivate this DAG while `deliver()` is awaiting Telegram or a
        120-second summary turn — and a late blind write would stamp
        `delivered_at` on the now-running DAG, permanently excluding the
        RETRY's outcome from every future sweep. Returns whether the write
        applied so the caller can tell "delivered" from "superseded".

        @codex P1 on e94cd42: that predicate alone loses the FAST-retry race.
        If the retried work terminalizes again before the original await
        returns, the row is terminal and undelivered once more, so the stale
        write succeeds and marks the NEW outcome delivered — which is exactly
        the permanent-exclusion bug the fence was added to prevent, just one
        step later. `generation` pins the write to the specific outcome the
        caller actually delivered.
        """
        async with self._db.session() as session:
            values: dict = {
                "delivered_at": datetime.now(UTC),
                "delivery_error": error,
            }
            result = await session.execute(
                update(ExecutionDAG)
                .where(ExecutionDAG.id == dag_id)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(ExecutionDAG.delivered_at.is_(None))
                .where(ExecutionDAG.status.in_(_TERMINAL_DAG_STATUSES))
                .where(ExecutionDAG.delivery_generation == generation)
                .values(**values)
            )
            await session.commit()
            return result.rowcount > 0

    async def save_delivery_summary(
        self, dag_id: UUID, generation: int, summary: str
    ) -> None:
        """F087: cache an agent-authored summary for reuse across retries.

        @codex P2 on da5dc06: with this absent, a Telegram outage after a
        successful summary leg re-ran a full LLM turn on every sweep — up to
        `dag_delivery_max_attempts` turns and duplicate episodes for a single
        DAG. Written before the delivery outcome is recorded so a crash in
        between still leaves the expensive work banked.

        Fenced like the other delivery writes (@codex P1 on fa988e7): a
        summary authored for the PREVIOUS outcome must not attach itself to a
        DAG that `retry_node` reactivated mid-delivery — the retry would then
        be announced with prose describing the run before it.
        """
        async with self._db.session() as session:
            await session.execute(
                update(ExecutionDAG)
                .where(ExecutionDAG.id == dag_id)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(ExecutionDAG.delivered_at.is_(None))
                .where(ExecutionDAG.status.in_(_TERMINAL_DAG_STATUSES))
                .where(ExecutionDAG.delivery_generation == generation)
                .values(delivery_summary=summary)
            )
            await session.commit()

    async def apply_retry(
        self,
        dag_id: UUID,
        primary: tuple[UUID, dict, Collection[str]],
        unblocks: list[tuple[UUID, dict, Collection[str]]],
        reactivate: bool,
    ) -> bool:
        """F087: apply every retry mutation AND the reactivation atomically.

        @codex P2 on a616310. Doing these as separate commits leaves an
        invalid state visible to the ordinary tick loop no matter which order
        they run in, which is why the previous reorder did not fix it:

        - resets first, reactivation last → the detached delivery sweep can
          select a still-terminal DAG on the OLD generation (so the fence
          cannot reject it) and announce an outcome built from half-reset
          nodes.
        - reactivation first, resets after → a tick loads a *running* DAG
          whose nodes are all still terminal, `_check_dag_completion` marks it
          failed again immediately, and the retry then strands a pending node
          inside a terminal DAG.

        There is no safe ordering because the invalid state is the split
        itself. One transaction removes the window rather than moving it: no
        observer ever sees a DAG whose status and node set disagree.

        Harness Phase 3 §3.3: each write is conditional on the status
        retry_node read (the third element of each tuple). If the retried
        node's own write — ``primary``, passed separately so no reorder can
        turn a lost primary into a partial retry — does not apply, the whole
        retry rolls back and False is returned. An unblock whose node moved on
        is simply skipped.
        """
        async with self._db.session() as session:
            scoped = select(ExecutionDAG.id).where(
                ExecutionDAG.agent_id == self._agent_id
            )
            writes = [(True, primary)] + [(False, u) for u in unblocks]
            for is_primary, (node_id, values, from_statuses) in writes:
                result = await session.execute(
                    update(DAGNode)
                    .where(DAGNode.id == node_id)
                    .where(DAGNode.dag_id.in_(scoped))
                    .where(DAGNode.status.in_(sorted(from_statuses)))
                    .values(**values)
                )
                if is_primary and result.rowcount != 1:
                    await session.rollback()
                    return False
            if reactivate:
                await session.execute(
                    update(ExecutionDAG)
                    .where(ExecutionDAG.id == dag_id)
                    .where(ExecutionDAG.agent_id == self._agent_id)
                    .values(
                        status="running",
                        started_at=datetime.now(UTC),
                        delivered_at=None,
                        delivery_attempts=0,
                        delivery_error=None,
                        delivery_summary=None,
                        delivery_generation=ExecutionDAG.delivery_generation + 1,
                        postmortem=None,  # a cancellation record describes the outcome being retried
                    )
                )
            await session.commit()
            return True

    async def reactivate_for_retry(self, dag_id: UUID) -> None:
        """F087: put a terminal DAG back to 'running' AND clear its delivery
        bookkeeping, in one transaction.

        @codex P2 on b3c78c3: ``retry_node`` left ``delivered_at`` set when it
        reactivated a DAG, so the sweep's ``delivered_at IS NULL`` predicate
        excluded the retry's outcome forever — and the stale attempt count,
        error and cached summary all described the PREVIOUS outcome.

        @codex P2 on 9ca8fcd: doing that reset in its own commit after the
        status update reintroduced the same two-phase-write hazard this PR
        fixed for token accounting. A crash in between left a *running* DAG
        carrying a stale ``delivered_at``, which is worse than either endpoint:
        it finishes normally after restart and is then silently never
        announced. Status and delivery state are one logical transition, so
        they commit together.

        Mirrors ``update_dag_status(dag_id, "running")`` for the status half,
        including the ``started_at`` refresh, so reactivation semantics are
        unchanged.
        """
        async with self._db.session() as session:
            await session.execute(
                update(ExecutionDAG)
                .where(ExecutionDAG.id == dag_id)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .values(
                    status="running",
                    started_at=datetime.now(UTC),
                    delivered_at=None,
                    delivery_attempts=0,
                    delivery_error=None,
                    delivery_summary=None,
                    # Invalidate any delivery still in flight for the previous
                    # outcome (@codex P1 on e94cd42).
                    delivery_generation=ExecutionDAG.delivery_generation + 1,
                    postmortem=None,  # a cancellation record describes the previous outcome
                )
            )
            await session.commit()

    async def bump_delivery_attempt(
        self, dag_id: UUID, generation: int, error: str
    ) -> int:
        """F087: record a failed delivery attempt. Returns the new count.

        Fenced like the other delivery writes (@codex P1 on fa988e7) so a
        failure belonging to the previous outcome cannot burn an attempt — or
        park a stale error — on a DAG that was reactivated mid-delivery.
        Returns 0 when the write did not apply.
        """
        async with self._db.session() as session:
            result = await session.execute(
                update(ExecutionDAG)
                .where(ExecutionDAG.id == dag_id)
                .where(ExecutionDAG.agent_id == self._agent_id)
                .where(ExecutionDAG.delivered_at.is_(None))
                .where(ExecutionDAG.status.in_(_TERMINAL_DAG_STATUSES))
                .where(ExecutionDAG.delivery_generation == generation)
                .values(
                    delivery_attempts=ExecutionDAG.delivery_attempts + 1,
                    delivery_error=error[:2000],
                )
                .returning(ExecutionDAG.delivery_attempts)
            )
            await session.commit()
            row = result.scalar_one_or_none()
            return int(row) if row is not None else 0
