"""Subtask queue manager -- CRUD and atomic dequeue for background tasks."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import String, case, cast, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB

from nous.brain import intentions
from nous.heart.job_runs import MAIL_KEY
from nous.storage.database import Database
from nous.storage.models import Goal, GoalSession, Subtask, TeamTask
from nous.team_task import PRIVATE_READ_KEY, STAMP_KEY

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from nous.brain.intentions import IntentionSpec

logger = logging.getLogger(__name__)

_PRIORITY_MAP = {"urgent": 50, "normal": 100, "low": 200}
_MAX_PENDING = 5
# The pending limit, for callers that keep places free below it (the F114 goal driver's queue headroom).
MAX_PENDING = _MAX_PENDING
# An id prefix a lookup accepts, once its hyphens are dropped: only hex digits, so no LIKE wildcard gets through.
_HEX_PREFIX_RE = re.compile(r"[0-9a-f]{1,32}")

# worker_id of a subtask its caller runs itself, in the calling turn
# (spawn_task with await_result, spawn_sync) instead of leaving it to a worker.
INLINE_WORKER_ID = "inline"


def _merge_metadata(patch: dict):
    # JSONB concatenation with an array or a JSON null would produce an array.
    current = case(
        (func.jsonb_typeof(Subtask.metadata_) == "object", Subtask.metadata_),
        else_=func.jsonb_build_object(),
    )
    return current.op("||")(cast(patch, JSONB))


def corrections(run) -> list[str]:
    """Corrections accepted for this run, in delivery order. Never inherited by a new run."""
    notes = (getattr(run, "metadata_", None) or {}).get("lead_corrections", [])
    return notes if isinstance(notes, list) else []


def queue_correction(run: Subtask, previous: list[str], text: str) -> bool:
    """Append under the caller's row lock, only to the exact brief it checked."""
    if run.status not in ("pending", "running") or previous != corrections(run) or len(previous) >= 4:
        return False
    # Both callers cap the message before the spawn gate appends any required guidance.
    if not text or text in previous:
        return False
    run.metadata_ = {**(run.metadata_ or {}), "lead_corrections": [*previous, text]}
    return True


class SubtaskQueueFull(ValueError):
    """Raised when the pending-subtask limit is reached.

    Audit DG-4 (2026-06-09): a dedicated type (subclass of ValueError for
    backward-compat with callers that ``except ValueError``) so the DAG
    orchestrator can distinguish transient queue congestion — which should
    DEFER a node — from a genuine launch failure, which fails it.
    """


class SubtaskManager:
    """Manages the subtask queue in heart.subtasks."""

    def __init__(self, database: Database, agent_id: str) -> None:
        self._db = database
        self._agent_id = agent_id

    async def team_run_active(self, run_id: UUID) -> bool:
        """A timed member must stop on a pause, even when its session remains open."""
        async with self._db.session() as s:
            return bool(await s.scalar(
                select(Subtask.id)
                .join(TeamTask, TeamTask.run_id == Subtask.id)
                .join(Goal, Goal.id == TeamTask.goal_id)
                .join(GoalSession, GoalSession.id == TeamTask.session_id)
                .where(
                    Subtask.id == run_id, Subtask.agent_id == self._agent_id, Subtask.status == "running",
                    TeamTask.agent_id == self._agent_id, Goal.agent_id == self._agent_id,
                    GoalSession.ended_at.is_(None), Goal.state == "active",
                    Goal.pending_request.is_distinct_from("stop"), Goal.pending_request.is_distinct_from("cancel"),
                    Goal.deadline_at.is_(None) | (Goal.deadline_at > func.clock_timestamp()),
                    TeamTask.server_run.is_(None) | (
                        (Goal.mode == "commands") & (Goal.mode_until > func.clock_timestamp())
                        & (Goal.server_access["generation"].astext == TeamTask.server_run["generation"].astext)
                    ),
                )
            ))

    async def mark_team_private_read(self, subtask_id: UUID) -> None:
        """Record a member's private tool access before dispatch, while its run still occupies its seat."""
        async with self._db.session() as session:
            marked = await session.execute(
                update(Subtask)
                .where(
                    Subtask.id == subtask_id, Subtask.agent_id == self._agent_id,
                    Subtask.status == "running", Subtask.metadata_.has_key(STAMP_KEY),
                )
                .values(metadata_=Subtask.metadata_.op("||")(cast({PRIVATE_READ_KEY: True}, JSONB)))
            )
            if marked.rowcount != 1:
                raise ValueError("the team member's run is no longer active")
            await session.commit()

    async def mark_read_mail(self, subtask_id: UUID) -> None:
        """Record on the run's own row that it opened mail from an unverified sender (``MAIL_KEY``), before the
        mail reaches its model. Every later write of the row merges its metadata, so the mark stays through a
        retry, a failure and a timeout. Raises when no row was marked."""
        async with self._db.session() as session:
            marked = await session.execute(
                update(Subtask)
                .where(Subtask.id == subtask_id, Subtask.agent_id == self._agent_id)
                .values(metadata_=_merge_metadata({MAIL_KEY: True}))
            )
            if marked.rowcount != 1:
                raise ValueError("the run's row was not found")
            await session.commit()

    async def read_mail_marks(self, subtask_ids: Sequence[UUID]) -> set[UUID]:
        """The runs among ``subtask_ids`` whose text may hold unverified mail: marked ones, and (fail closed) rows
        that cannot be found or whose metadata is not an object. Raises when the read fails."""
        async with self._db.session() as session:
            rows = dict(
                (
                    await session.execute(
                        select(Subtask.id, Subtask.metadata_).where(
                            Subtask.agent_id == self._agent_id, Subtask.id.in_(list(subtask_ids))
                        )
                    )
                ).all()
            )
        return {sid for sid in subtask_ids if not isinstance(meta := rows.get(sid), dict) or MAIL_KEY in meta}

    async def create(
        self,
        task: str,
        parent_session_id: str | None = None,
        priority: str = "normal",
        timeout: int = 120,
        notify: bool = False,
        metadata: dict | None = None,
        frame_type: str | None = None,
        model: str | None = None,
        # F061 additions — all optional; NULL persisted when None.
        output_format: str | None = None,
        success_criteria: str | None = None,
        dag_node_id: UUID | None = None,
        # F062 addition — caller-supplied JSON Schema for the result payload.
        payload_schema: dict | None = None,
        # F092.2 — caller-supplied primary key. app.act must persist the
        # retirement identity (the id) durably BEFORE the row becomes
        # runnable: a committed pending row can be dequeued immediately,
        # and cancel() does not preempt a worker, so writing the id after
        # create leaves an untrackable window. Pre-generating the id closes
        # it: the guard stamp carries the id first, then the row commits.
        subtask_id: UUID | None = None,
        # A caller that runs the subtask itself claims it in this INSERT, so
        # dequeue() never sees it pending and no worker runs it a second time.
        worker_id: str | None = None,
        # F098: channel the spawning turn ran on (routes the result).
        parent_channel: str | None = None,
        # F099 I1: the intention behind this spawn, written in this transaction.
        intention: IntentionSpec | None = None,
        # F114: the caller's transaction. The rows are written in it and not
        # committed: nothing is published (no worker can dequeue it) until the
        # caller commits, and a rollback leaves neither row.
        session: AsyncSession | None = None,
    ) -> Subtask:
        """Create a new subtask: pending, or already running for ``worker_id``.

        Raises ValueError if the pending limit is reached.

        With ``intention``, its ``brain.intentions`` row is written in the same
        transaction, and the row carries the lineage stamp (``metadata.intention``)
        that its turn's ExecutionContext reads (I3). ``IntentionRootClosed`` /
        ``IntentionParentMissing`` propagate, and then neither row exists.

        With ``session``, that transaction is the caller's and this does not
        commit (the goal driver publishes a session's first subtask together
        with the session's root id). Without it, as before, it commits its own.
        """
        pri_val = _PRIORITY_MAP.get(priority, 100)
        own = session is None

        async with self._db.session() if own else nullcontext(session) as session:
            # Check pending limit
            count = await session.scalar(
                select(func.count())
                .select_from(Subtask)
                .where(Subtask.agent_id == self._agent_id)
                .where(Subtask.status == "pending")
            )
            if count >= _MAX_PENDING:
                raise SubtaskQueueFull(
                    f"pending subtask limit ({_MAX_PENDING}) reached"
                )

            prepared = None
            if intention is not None:
                prepared = await intentions.prepare_intention(session, self._agent_id, intention)
                metadata = {**(metadata or {}), "intention": prepared.stamp}

            subtask = Subtask(
                **({"id": subtask_id} if subtask_id is not None else {}),
                agent_id=self._agent_id,
                parent_session_id=parent_session_id,
                parent_channel=parent_channel,
                task=task,
                priority=pri_val,
                timeout_seconds=timeout,
                notify=notify,
                metadata_=metadata or {},
                frame_type=frame_type,
                model=model,
                output_format=output_format,
                success_criteria=success_criteria,
                dag_node_id=dag_node_id,
                payload_schema=payload_schema,
                **(
                    {"status": "running", "worker_id": worker_id, "started_at": datetime.now(UTC)}
                    if worker_id is not None
                    else {}
                ),
            )
            session.add(subtask)
            await session.flush()  # the id the intention points at
            if prepared is not None:
                await intentions.insert_prepared(
                    session, self._agent_id, prepared, source_kind=intentions.SOURCE_SUBTASK, source_id=subtask.id
                )
            if own:
                await session.commit()
            else:
                await session.flush()
            await session.refresh(subtask)
            logger.info(
                "Created subtask %s%s: %s",
                subtask.id.hex[:8],
                "" if own else " (in the caller's transaction)",
                task[:80],
            )
            return subtask

    async def resume_helper(self, s, run, brief, intention):
        """Caller holds the blocked row and checked the answer. Publish its one successor atomically."""
        if (run.agent_id != self._agent_id or run.status != "completed" or run.final_outcome != "incomplete_blocked"
                or run.dag_node_id or not run.started_at or not run.completed_at):
            raise ValueError("This helper cannot be continued.")
        meta = run.metadata_ or {}
        source = meta.get("helper")
        if not source or meta.get("answered_by"):
            raise ValueError("This helper has already been answered.")
        # Only copy the worker's approved tool and persona stamp. Lineage and run-local flags are never copied.
        worker = {"worker": meta["worker"]} if "worker" in meta else {}
        helper = {"turn": source["turn"], "previous": str(run.id)}
        follow = await self.create(
            brief, parent_session_id=run.parent_session_id, parent_channel=run.parent_channel,
            priority=next(k for k, v in _PRIORITY_MAP.items() if v == run.priority),
            timeout=run.timeout_seconds, notify=run.notify, metadata={**worker, "helper": helper},
            model=run.model, frame_type=run.frame_type, output_format=run.output_format,
            success_criteria=run.success_criteria, payload_schema=run.payload_schema, intention=intention, session=s,
        )
        run.metadata_ = {**meta, "answered_by": str(follow.id)}
        return follow

    async def dequeue(self, worker_id: str) -> Subtask | None:
        """Atomically dequeue the highest-priority pending subtask."""
        async with self._db.session() as session:
            # SELECT FOR UPDATE SKIP LOCKED
            result = await session.execute(
                select(Subtask)
                .where(Subtask.agent_id == self._agent_id)
                .where(Subtask.status == "pending")
                .order_by(Subtask.priority, Subtask.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            subtask = result.scalar_one_or_none()
            if subtask is None:
                return None

            subtask.status = "running"
            subtask.worker_id = worker_id
            subtask.started_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(subtask)
            logger.info(
                "Dequeued subtask %s -> %s", subtask.id.hex[:8], worker_id
            )
            return subtask

    async def complete(
        self,
        subtask_id: UUID,
        result: str,
        *,
        # F061 additions — when None, the column is left at its existing value.
        final_outcome: str | None = None,
        report_jsonb: dict | None = None,
        attempts: int | None = None,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        tool_calls_made: int | None = None,
        # F062 addition — when None, payload_schema_valid is left untouched.
        payload_schema_valid: bool | None = None,
        # F107: True for a run with nothing to deliver, so no reader picks it up.
        delivered: bool | None = None,
        # F113: keys merged into the row's metadata in the same UPDATE; every other key stays.
        metadata_patch: dict | None = None,
    ) -> None:
        """Mark a subtask as completed with its result."""
        values: dict = {
            "status": "completed",
            "result": result,
            "completed_at": datetime.now(UTC),
        }
        if final_outcome is not None:
            values["final_outcome"] = final_outcome
        if report_jsonb is not None:
            values["report_jsonb"] = report_jsonb
        if attempts is not None:
            values["attempts"] = attempts
        if tokens_in is not None:
            values["tokens_in"] = tokens_in
        if tokens_out is not None:
            values["tokens_out"] = tokens_out
        if tool_calls_made is not None:
            values["tool_calls_made"] = tool_calls_made
        if payload_schema_valid is not None:
            values["payload_schema_valid"] = payload_schema_valid
        if delivered is not None:
            values["delivered"] = delivered
        if metadata_patch is not None:
            values["metadata_"] = _merge_metadata(metadata_patch)

        async with self._db.session() as session:
            # Audit DG-2/HT-4: do not resurrect an already-terminal row. A
            # subtask cancelled mid-flight (or already completed/failed by
            # another path) must stay terminal — a stale worker finishing its
            # in-flight execution must not overwrite 'cancelled' with
            # 'completed'. Guard the UPDATE on a non-terminal current status.
            result = await session.execute(
                update(Subtask)
                .where(Subtask.id == subtask_id)
                .where(Subtask.status.notin_(("cancelled", "completed", "failed")))
                .values(**values)
            )
            await session.commit()
            if result.rowcount == 0:
                logger.info(
                    "Skipped completing subtask %s — already terminal (e.g. cancelled)",
                    subtask_id.hex[:8],
                )
                await self.record_cancelled_usage(
                    subtask_id,
                    attempts=attempts,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    tool_calls_made=tool_calls_made,
                )
                return
            # F061: include outcome in log so operators can grep for the new
            # 5-state enum (completed / incomplete_blocked / ...). Falls back
            # to the legacy message when no outcome was supplied.
            if final_outcome is not None:
                logger.info(
                    "Completed subtask %s outcome=%s", subtask_id.hex[:8], final_outcome,
                )
            else:
                logger.info("Completed subtask %s", subtask_id.hex[:8])

    async def fail(
        self,
        subtask_id: UUID,
        error: str,
        *,
        # F061 additions — same semantics as complete().
        final_outcome: str | None = None,
        report_jsonb: dict | None = None,
        attempts: int | None = None,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        tool_calls_made: int | None = None,
        # F062 addition — same semantics as complete(). Set False when the
        # final attempt's schema validation failed; left untouched otherwise.
        payload_schema_valid: bool | None = None,
        result: str | None = None,
        metadata_patch: dict | None = None,
    ) -> None:
        """Fail the run, optionally retaining a partial result in the same guarded update."""
        values: dict = {
            "status": "failed",
            "error": error,
            "completed_at": datetime.now(UTC),
        }
        if result is not None:
            values["result"] = result
        if metadata_patch is not None:
            values["metadata_"] = _merge_metadata(metadata_patch)
        if final_outcome is not None:
            values["final_outcome"] = final_outcome
        if report_jsonb is not None:
            values["report_jsonb"] = report_jsonb
        if attempts is not None:
            values["attempts"] = attempts
        if tokens_in is not None:
            values["tokens_in"] = tokens_in
        if tokens_out is not None:
            values["tokens_out"] = tokens_out
        if tool_calls_made is not None:
            values["tool_calls_made"] = tool_calls_made
        if payload_schema_valid is not None:
            values["payload_schema_valid"] = payload_schema_valid

        async with self._db.session() as session:
            # Audit DG-2/HT-4: same terminal-state guard as complete() — a
            # cancelled (or otherwise terminal) subtask must not be overwritten
            # with 'failed' by a stale worker finishing its in-flight run.
            result = await session.execute(
                update(Subtask)
                .where(Subtask.id == subtask_id)
                .where(Subtask.status.notin_(("cancelled", "completed", "failed")))
                .values(**values)
            )
            await session.commit()
            if result.rowcount == 0:
                logger.info(
                    "Skipped failing subtask %s — already terminal (e.g. cancelled)",
                    subtask_id.hex[:8],
                )
                await self.record_cancelled_usage(
                    subtask_id,
                    attempts=attempts,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    tool_calls_made=tool_calls_made,
                )
                return
            if final_outcome is not None:
                logger.warning(
                    "Failed subtask %s outcome=%s: %s",
                    subtask_id.hex[:8], final_outcome, error,
                )
            else:
                logger.warning("Failed subtask %s: %s", subtask_id.hex[:8], error)

    async def cancel(self, subtask_id: UUID) -> bool:
        """Cancel a pending OR running subtask. Returns False if already terminal.

        Audit DG-2 (2026-06-09): previously only ``status == 'pending'`` rows
        could be cancelled, so cancelling a DAG / stall-teardown / budget
        teardown left a RUNNING subtask executing — leaking a worker and tokens
        with no way to stop it. Cancellation now flips a running row to
        'cancelled' immediately, making it terminal for DAG accounting; the
        in-flight worker is bounded by the subtask timeout and its eventual
        complete()/fail() is a no-op thanks to the terminal-state guard there,
        except for its usage (record_cancelled_usage, #586).
        (The worker is not asyncio-cancelled mid-call — true preemption is a
        deeper enhancement; this bounds the leak rather than eliminating it.)

        F061 round 4 P2-E: also sets ``final_outcome='cancelled'`` so the
        dashboard's outcome card distinguishes user-cancelled rows from
        legacy pre-flag NULL rows (which bucket as 'unknown').
        """
        async with self._db.session() as session:
            result = await session.execute(
                update(Subtask)
                .where(Subtask.id == subtask_id)
                .where(Subtask.status.in_(("pending", "running")))
                .values(
                    status="cancelled",
                    final_outcome="cancelled",
                    completed_at=datetime.now(UTC),
                )
            )
            await session.commit()
            return result.rowcount > 0

    async def record_cancelled_usage(
        self,
        subtask_id: UUID,
        *,
        attempts: int | None = None,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        tool_calls_made: int | None = None,
    ) -> bool:
        """Store the usage of a run whose subtask was cancelled under it (#586).

        cancel() does not stop the worker, and the terminal-state guard turns
        its complete()/fail() into a no-op, so the counters of a subtask
        cancelled mid-run stayed 0 — and the DAG roll-up summed that 0. This
        write touches only the counters, never status, result or error, and
        only on a cancelled row. Each value is the run's cumulative total, so
        it is kept with GREATEST: writing the same usage twice adds nothing.

        ``attempts`` > 0 is also the sign the DAG roll-up waits for: the run
        has reported, so the counters are final. Returns whether a row was
        written.
        """
        counters = {
            "attempts": attempts,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "tool_calls_made": tool_calls_made,
        }
        values = {
            name: func.greatest(getattr(Subtask, name), value) for name, value in counters.items() if value is not None
        }
        if not values:
            return False
        async with self._db.session() as session:
            result = await session.execute(
                update(Subtask).where(Subtask.id == subtask_id).where(Subtask.status == "cancelled").values(**values)
            )
            await session.commit()
            return result.rowcount > 0

    async def get(self, subtask_id: UUID) -> Subtask | None:
        """Get a subtask by ID."""
        async with self._db.session() as session:
            return await session.get(Subtask, subtask_id)

    async def find_cancellable_by_id_prefix(self, prefix: str, limit: int = 10) -> list[Subtask]:
        """This agent's pending or running subtasks (the ones ``cancel`` can still stop) whose id starts with
        ``prefix``, newest first.

        Hyphens do not count: the prefix and ``id::text`` are both compared without them, so ``3745ab2c1111``
        and ``3745ab2c-1111`` find the same task. Anything else but hex digits returns [] before the query,
        and the value is bound and LIKE-escaped. The prefix is lowercased: ``id::text`` is lowercase and
        ``LIKE`` is case-sensitive.
        """
        digits = prefix.replace("-", "").lower()
        if not _HEX_PREFIX_RE.fullmatch(digits):
            return []
        async with self._db.session() as session:
            result = await session.execute(
                select(Subtask)
                .where(Subtask.agent_id == self._agent_id)
                .where(Subtask.status.in_(("pending", "running")))
                .where(func.replace(cast(Subtask.id, String), "-", "").startswith(digits, autoescape=True))
                .order_by(Subtask.created_at.desc())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def get_by_spawn_sync_token(self, token: str) -> Subtask | None:
        """F062: get a subtask by its metadata-embedded spawn_sync token.

        Race-free lookup that does NOT clobber parent_session_id — the caller's
        session linkage is preserved (so the cognitive layer's delivery sweep
        still finds the row). Used exclusively by spawn_sync. Returns the most
        recently created row whose metadata.f062_spawn_sync_token matches.
        """
        async with self._db.session() as session:
            # Match the established codebase pattern at
            # nous/handlers/task_scheduler.py:99 — `.astext` renders the
            # JSONB ->> operator on asyncpg without the surrounding quotes
            # that `.as_string()` may include. Verified by the smoke test
            # in test_f062_get_by_spawn_sync_token.py.
            result = await session.execute(
                select(Subtask)
                .where(Subtask.agent_id == self._agent_id)
                .where(
                    Subtask.metadata_["f062_spawn_sync_token"].astext == token
                )
                .order_by(Subtask.created_at.desc())
                .limit(1)
            )
            return result.scalar_one_or_none()

    async def list(
        self,
        status: str | None = None,
        limit: int = 20,
    ) -> list[Subtask]:
        """List subtasks, optionally filtered by status."""
        async with self._db.session() as session:
            q = (
                select(Subtask)
                .where(Subtask.agent_id == self._agent_id)
                .order_by(Subtask.created_at.desc())
                .limit(limit)
            )
            if status:
                q = q.where(Subtask.status == status)
            result = await session.execute(q)
            return list(result.scalars().all())

    async def get_undelivered(self, parent_session_id: str) -> list[Subtask]:
        """Get completed/failed subtasks not yet delivered to parent session."""
        async with self._db.session() as session:
            result = await session.execute(
                select(Subtask)
                .where(Subtask.agent_id == self._agent_id)
                .where(Subtask.parent_session_id == parent_session_id)
                .where(Subtask.status.in_(["completed", "failed"]))
                .where(Subtask.delivered.is_(False))
                .order_by(Subtask.completed_at)
            )
            return list(result.scalars().all())

    async def mark_delivered(self, subtask_ids: list[UUID]) -> None:
        """Mark subtasks as delivered to parent session."""
        if not subtask_ids:
            return
        async with self._db.session() as session:
            await session.execute(
                update(Subtask)
                .where(Subtask.id.in_(subtask_ids))
                .values(delivered=True)
            )
            await session.commit()

    async def reclaim_stale(self) -> int:
        """Re-enqueue running subtasks that exceeded their timeout. A run of a goal's team is not among them:
        ``nous.goals.team_work`` settles those."""
        async with self._db.session() as session:
            now = datetime.now(UTC)
            # Find running tasks past their timeout
            result = await session.execute(
                update(Subtask)
                .where(Subtask.agent_id == self._agent_id)
                .where(Subtask.status == "running")
                .where(
                    Subtask.started_at + Subtask.timeout_seconds * text("interval '1 second'") < now
                )
                .where(Subtask.metadata_.has_key(STAMP_KEY).is_not(True))
                .values(status="pending", worker_id=None, started_at=None)
            )
            await session.commit()
            if result.rowcount > 0:
                logger.warning("Reclaimed %d stale subtasks", result.rowcount)
            return result.rowcount

    async def cancel_orphaned_inline(self) -> None:
        """Cancel the inline subtasks a previous process left running.

        An inline subtask (worker ``INLINE_WORKER_ID``) runs in its caller's
        turn, so it never outlives the process that ran it. One still running
        when the worker pool starts was cut off without being closed: a
        redeploy kills a turn instead of cancelling it. It ends as a cancelled
        inline call does and is never re-queued, so no worker runs it again.
        Run before reclaim_stale(), which would re-queue it once past its timeout.

        Assumes one Nous process per (database, agent_id), as the execution
        ledger does: a second process starting would cancel the first one's
        running inline calls (no call runs twice either way).
        """
        async with self._db.session() as session:
            result = await session.execute(
                update(Subtask)
                .where(Subtask.agent_id == self._agent_id)
                .where(Subtask.status == "running")
                .where(Subtask.worker_id == INLINE_WORKER_ID)
                .values(status="cancelled", final_outcome="cancelled", completed_at=datetime.now(UTC))
            )
            await session.commit()
            if result.rowcount > 0:
                logger.warning("Cancelled %d inline subtasks a previous process left running", result.rowcount)

    async def count_by_status(self) -> dict[str, int]:
        """Count subtasks grouped by status."""
        async with self._db.session() as session:
            result = await session.execute(
                select(Subtask.status, func.count())
                .where(Subtask.agent_id == self._agent_id)
                .group_by(Subtask.status)
            )
            return dict(result.all())
