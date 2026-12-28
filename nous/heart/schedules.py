"""Schedule manager -- CRUD and due-task operations for recurring/timed tasks."""

import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from croniter import croniter
from sqlalchemy import String, cast, func, insert, or_, select, update

from nous import undo_journal
from nous.brain import intentions
from nous.brain.intentions import IntentionSpec
from nous.heart.job_runs import FIX_KEY
from nous.storage.database import Database
from nous.storage.models import Agent, Schedule

logger = logging.getLogger(__name__)

# Intention states in which a schedule's container no longer accepts fires.
_CLOSED_INTENTION_STATES = ("closed", "cancelled", "expired")

# F101: the values of heart.schedules.concurrency_policy / catch_up_policy (migration 091 CHECKs).
CONCURRENCY_POLICIES = ("coalesce_if_active", "skip_if_active", "always_enqueue")
CATCH_UP_POLICIES = ("skip_missed", "enqueue_missed_with_cap")
CATCH_UP_CAP_MAX = 25
# An id prefix a lookup accepts, once its hyphens are dropped: only hex digits, so no LIKE wildcard gets through.
_HEX_PREFIX_RE = re.compile(r"[0-9a-f]{1,32}")


class ScheduleManager:
    """Manages scheduled tasks in heart.schedules."""

    def __init__(self, database: Database, agent_id: str, *, member_mode: bool = False) -> None:
        self._member_mode = member_mode
        self._db = database
        self._agent_id = agent_id

    async def _check_member_schedule(self, session, schedule_id, interval, cron_expr) -> None:
        if interval is not None and interval < 3600:
            raise ValueError("Leave at least one hour between runs of a schedule")
        if cron_expr:
            cron = croniter(cron_expr, datetime.now(UTC))
            previous = cron.get_next(datetime)
            for _ in range(49):
                following = cron.get_next(datetime)
                if following - previous < timedelta(hours=1):
                    raise ValueError("Leave at least one hour between runs of a schedule")
                previous = following

        # The seed gives this instance one durable row, even with zero schedules.
        (await session.execute(select(Agent.id).where(Agent.id == self._agent_id).with_for_update())).scalar_one()
        count = select(func.count()).select_from(Schedule).where(
            Schedule.agent_id == self._agent_id, Schedule.active.is_(True)
        )
        if schedule_id is not None:
            count = count.where(Schedule.id != schedule_id)
        if await session.scalar(count) >= 10:
            raise ValueError("At most 10 active schedules. Cancel one before adding another.")

    async def create(
        self,
        task: str,
        schedule_type: str,
        fire_at: datetime | None = None,
        interval_seconds: int | None = None,
        cron_expr: str | None = None,
        notify: bool = False,
        timeout: int = 120,
        max_fires: int | None = None,
        session_id: str | None = None,
        metadata: dict | None = None,
        model: str | None = None,
        frame_type: str | None = None,
        continuation_turns: int = 0,
        continuation_prompt: str | None = None,
        intention: IntentionSpec | None = None,
        concurrency_policy: str = "coalesce_if_active",
        catch_up_policy: str = "skip_missed",
        catch_up_cap: int | None = None,
    ) -> Schedule:
        """Create a new schedule.

        Raises ``ValueError`` for an unknown F101 policy, a cap outside 1..25, or always_enqueue
        together with continuation_turns.
        """
        if concurrency_policy not in CONCURRENCY_POLICIES:
            raise ValueError(f"concurrency_policy must be one of {', '.join(CONCURRENCY_POLICIES)}")
        if catch_up_policy not in CATCH_UP_POLICIES:
            raise ValueError(f"catch_up_policy must be one of {', '.join(CATCH_UP_POLICIES)}")
        if catch_up_cap is not None and not 1 <= catch_up_cap <= CATCH_UP_CAP_MAX:
            raise ValueError(f"catch_up_cap must be between 1 and {CATCH_UP_CAP_MAX}")
        if concurrency_policy == "always_enqueue" and continuation_turns > 0:
            # The runs of one continuation cycle share a session, so they would queue on its lock.
            raise ValueError("concurrency_policy always_enqueue cannot be combined with continuation_turns > 0")
        # Compute next_fire_at
        now = datetime.now(UTC)
        if schedule_type == "once":
            next_fire = fire_at
        elif cron_expr:
            cron = croniter(cron_expr, now)
            next_fire = cron.get_next(datetime)
        elif interval_seconds:
            next_fire = now + timedelta(seconds=interval_seconds)
        else:
            raise ValueError("Recurring schedule needs interval_seconds or cron_expr")

        async with self._db.session() as session:
            if self._member_mode:
                await self._check_member_schedule(session, None, interval_seconds, cron_expr)
                notify = True
                catch_up_policy = "skip_missed"
                model = None
            # F099 I1: a schedule's intention is its container (section 4.1 Schedules).
            prepared = (
                await intentions.prepare_intention(session, self._agent_id, intention)
                if intention is not None
                else None
            )
            schedule = Schedule(
                agent_id=self._agent_id,
                task=task,
                schedule_type=schedule_type,
                fire_at=fire_at,
                interval_seconds=interval_seconds,
                cron_expr=cron_expr,
                next_fire_at=next_fire,
                notify=notify,
                timeout_seconds=timeout,
                max_fires=max_fires,
                created_by_session=session_id,
                metadata_=metadata or {},
                model=model,
                frame_type=frame_type,
                continuation_turns=continuation_turns,
                continuation_prompt=continuation_prompt,
                concurrency_policy=concurrency_policy,
                catch_up_policy=catch_up_policy,
                catch_up_cap=catch_up_cap,
            )
            session.add(schedule)
            await session.flush()
            if prepared is not None:
                await intentions.insert_prepared(
                    session, self._agent_id, prepared, source_kind=intentions.SOURCE_SCHEDULE, source_id=schedule.id
                )
            await session.commit()
            await session.refresh(schedule)
            # Undo journal: before a create there was no row.
            await undo_journal.record_safe(
                undo_journal.KIND_SCHEDULE, "create", str(schedule.id), None, label=task[:80]
            )
            logger.info(
                "Created %s schedule %s: %s (next: %s)",
                schedule_type, schedule.id.hex[:8], task[:80], next_fire,
            )
            return schedule

    async def get_due(self, now: datetime) -> list[Schedule]:
        """Get all active schedules whose next_fire_at <= now."""
        async with self._db.session() as session:
            result = await session.execute(
                select(Schedule)
                .where(Schedule.agent_id == self._agent_id)
                .where(Schedule.active.is_(True))
                .where(Schedule.next_fire_at <= now)
                .order_by(Schedule.next_fire_at)
            )
            return list(result.scalars().all())

    async def set_continuation_session(
        self, schedule_id: UUID, session_id: str
    ) -> None:
        """F064.5 v1: pin a stable session_id for a continuation cycle.

        Called at the START of a continuation cycle when previous fire had
        no continuation_session_id. Resets continuation_count to 1 since
        this fire is the first in the cycle.
        """
        async with self._db.session() as session:
            await session.execute(
                update(Schedule)
                .where(Schedule.id == schedule_id)
                .values(continuation_session_id=session_id, continuation_count=1)
            )
            await session.commit()

    async def bump_continuation_count(self, schedule_id: UUID) -> None:
        """F064.5 v1: increment continuation_count for an in-progress cycle.

        Counts DISPATCHES (not successes) per plan §8.2 — a failed fire
        still consumes its slot. Simpler invariant, less footgun than
        success-counting.
        """
        async with self._db.session() as session:
            schedule = await session.get(Schedule, schedule_id)
            if schedule is None:
                return
            schedule.continuation_count += 1
            await session.commit()

    async def reset_continuation(self, schedule_id: UUID) -> None:
        """F064.5 v1: end a continuation cycle. NULLs the session_id and
        zeroes the count so the next fire starts a fresh cycle (or a
        fresh single-shot if continuation_turns is 0).
        """
        async with self._db.session() as session:
            await session.execute(
                update(Schedule)
                .where(Schedule.id == schedule_id)
                .values(continuation_session_id=None, continuation_count=0)
            )
            await session.commit()

    async def set_metadata(self, schedule_id: UUID, key: str, value: dict, *, task: str | None = None) -> None:
        """Set one key of the schedule's metadata under a row lock, optionally replacing the task text.

        Other keys are kept, and concurrent writers of different keys do not lose each other's write.
        Raises ``ValueError`` when the schedule does not exist for this agent. Not recorded in the undo journal.
        """
        async with self._db.session() as session:
            schedule = (
                await session.execute(
                    select(Schedule)
                    .where(Schedule.id == schedule_id, Schedule.agent_id == self._agent_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if schedule is None:
                raise ValueError(f"Schedule {schedule_id} not found")
            if self._member_mode and schedule.active and task is not None:
                await self._check_member_schedule(session, schedule.id, schedule.interval_seconds, schedule.cron_expr)
            schedule.metadata_ = {**(schedule.metadata_ or {}), key: value}
            if task is not None:
                schedule.task = task
            await session.commit()

    async def advance(
        self, schedule_id: UUID, fired_at: datetime, fires: int = 1, *, after: datetime | None = None
    ) -> None:
        """Advance a recurring schedule after firing.

        ``fires`` is how many runs this check started (F101: 0 when every one was
        coalesced or skipped, more than 1 for a catch-up); the slot moves on either way.
        ``after`` (F101 catch-up): the time the next slot follows, when not ``fired_at``.
        """
        if after is None:
            after = fired_at
        async with self._db.session() as session:
            schedule = await session.get(Schedule, schedule_id)
            if schedule is None:
                return

            schedule.fire_count += fires
            if fires:
                schedule.last_fired_at = fired_at

            # Check max_fires
            if schedule.max_fires and schedule.fire_count >= schedule.max_fires:
                schedule.active = False
                schedule.next_fire_at = None
            elif schedule.cron_expr:
                cron = croniter(schedule.cron_expr, after)
                schedule.next_fire_at = cron.get_next(datetime)
                # A late poll must not squeeze two hourly fires together or skip a whole slot.
                if self._member_mode and schedule.last_fired_at:
                    schedule.next_fire_at = max(schedule.next_fire_at, schedule.last_fired_at + timedelta(hours=1))
            elif schedule.interval_seconds:
                schedule.next_fire_at = after + timedelta(
                    seconds=schedule.interval_seconds
                )
            else:
                # One-shot schedule or missing timing: deactivate
                schedule.active = False
                schedule.next_fire_at = None

            await session.commit()
            logger.info(
                "Advanced schedule %s (fire #%d, next: %s)",
                schedule_id.hex[:8], schedule.fire_count, schedule.next_fire_at,
            )
            deactivated = not schedule.active
        if deactivated:
            await self._close_container(schedule_id)

    async def _close_container(self, schedule_id: UUID) -> None:
        """F099: a schedule that no longer fires closes its container intention.

        Its own transaction, after the deactivation committed. Closing is
        bookkeeping, and a failure here must never leave a schedule active
        (a one-shot schedule would fire again). A close that fails here, or
        never runs because the process exits first, is repaired by the
        reconciler's intentions pass (intentions.close_finished_containers).
        A schedule created with intentions off has no container, and this
        closes nothing.
        """
        try:
            async with self._db.session() as session:
                await intentions.close_for_source(
                    session, self._agent_id, intentions.SOURCE_SCHEDULE, schedule_id, with_result=False
                )
                await session.commit()
        except Exception:
            logger.warning("F099: could not close the container of schedule %s", schedule_id.hex[:8], exc_info=True)

    async def deactivate(self, schedule_id: UUID) -> None:
        """Deactivate a schedule, and close its F099 container intention."""
        async with self._db.session() as session:
            async with undo_journal.discard_on_failure() as snapshot:
                if undo_journal.get_journal() is not None:
                    await self._record_before_deactivate(session, schedule_id, snapshot)
                await session.execute(
                    update(Schedule)
                    .where(Schedule.id == schedule_id)
                    .values(active=False)
                )
                await session.commit()
            logger.info("Deactivated schedule %s", schedule_id.hex[:8])
        await self._close_container(schedule_id)

    async def restore_row(
        self,
        schedule_id: UUID,
        before: dict[str, Any] | None,
        *,
        on_current: Callable[[Mapping[str, Any] | None], Awaitable[None]],
    ) -> tuple[bool, str]:
        """Undo journal: put schedule ``schedule_id`` back to ``before`` (its
        column values), or, when ``before`` is None (the snapshot was taken
        at its create), deactivate it -- never a delete. ``on_current`` gets
        the row as it is now, under the row lock, before anything changes;
        if it raises, nothing changes. A row restored active whose F099
        container intention is no longer open is restored inactive instead:
        a restore never re-arms work against a closed intention."""
        table = Schedule.__table__
        async with self._db.session() as session:
            current = (
                await session.execute(
                    select(table)
                    .where(table.c.id == schedule_id)
                    .where(table.c.agent_id == self._agent_id)
                    .with_for_update()
                )
            ).mappings().first()
            if before is None and (current is None or not current["active"]):
                return True, f"schedule {schedule_id} is already absent or inactive"
            if before is not None and (before.get("agent_id") != self._agent_id or before.get("id") != schedule_id):
                return False, "snapshot belongs to another schedule or agent; nothing changed"
            await on_current(dict(current) if current is not None else None)
            if before is None:
                await session.execute(update(table).where(table.c.id == schedule_id).values(active=False))
                await session.commit()
                deactivated = True
            else:
                values = dict(before)
                note = ""
                if values.get("active"):
                    state = await self._container_state(session, schedule_id)
                    if state in _CLOSED_INTENTION_STATES:
                        values["active"] = False
                        note = f"; restored inactive because its container intention is {state}"
                if self._member_mode and values.get("active"):
                    await self._check_member_schedule(
                        session, schedule_id, values.get("interval_seconds"), values.get("cron_expr")
                    )
                    values.update(notify=True, catch_up_policy="skip_missed", model=None)
                if current is None:
                    await session.execute(insert(table).values(**values))
                else:
                    values.pop("id")
                    # A fire may have committed after the snapshot: its
                    # progress is never rewound, or the same run fires twice.
                    for column in ("fire_count", "last_fired_at", "next_fire_at"):
                        values[column] = current[column]
                    await session.execute(update(table).where(table.c.id == schedule_id).values(**values))
                await session.commit()
                return True, f"restored schedule {schedule_id}{note}"
        if deactivated:
            await self._close_container(schedule_id)
        return True, f"deactivated schedule {schedule_id} (undoing its create; rows are never deleted)"

    async def _record_before_deactivate(
        self, session: Any, schedule_id: UUID, snapshot: undo_journal.PendingSnapshot
    ) -> None:
        """Undo journal: the row before a deactivate, read under its row lock
        in the deactivate's own transaction, so a fire cannot commit between
        the snapshot and the deactivate (never raises: the reads run in a
        savepoint, and a failed one leaves the deactivate's transaction
        intact). A schedule with an F099 container intention is recorded but
        not restorable: the deactivate closes the container, and restore
        never re-arms work against a closed intention. Recorded through
        ``snapshot``, so the deactivate can discard it if it does not commit."""
        try:
            table = Schedule.__table__
            async with session.begin_nested():
                prior = (
                    await session.execute(select(table).where(table.c.id == schedule_id).with_for_update())
                ).mappings().first()
                if prior is None:
                    return
                container = await self._container_state(session, schedule_id)
        except Exception:
            logger.warning("Undo journal: could not read schedule %s before deactivate", schedule_id, exc_info=True)
            return
        row = dict(prior)
        meta = row.get("metadata")
        if isinstance(meta, dict) and FIX_KEY in meta:
            # The journal is a file the agent can read: a check-and-fix record holds score-derived counts.
            row["metadata"] = {k: v for k, v in meta.items() if k != FIX_KEY}
        await snapshot.record(
            undo_journal.KIND_SCHEDULE,
            "deactivate",
            str(schedule_id),
            undo_journal.encode_row(row),
            label=prior["task"][:80],
            restorable=container is None,
            note="its F099 container intention is closed by this deactivate" if container else None,
        )

    async def _container_state(self, session: Any, schedule_id: UUID) -> str | None:
        """The state of schedule ``schedule_id``'s F099 container intention, or None without one."""
        from nous.storage.models import Intention

        return (
            await session.execute(
                select(Intention.state).where(
                    Intention.agent_id == self._agent_id,
                    Intention.source_kind == intentions.SOURCE_SCHEDULE,
                    Intention.source_id == str(schedule_id),
                )
            )
        ).scalar_one_or_none()

    async def get(self, schedule_id: UUID) -> Schedule | None:
        """Get a schedule by ID."""
        async with self._db.session() as session:
            return await session.get(Schedule, schedule_id)

    async def find_active_by_id_prefix(self, prefix: str, limit: int = 10) -> list[Schedule]:
        """This agent's active schedules whose id starts with ``prefix``, newest first.

        Hyphens do not count: the prefix and ``id::text`` are both compared without them. Anything else but
        hex digits returns [] before the query, and the value is bound and LIKE-escaped. The prefix is
        lowercased: ``id::text`` is lowercase and ``LIKE`` is case-sensitive.
        """
        digits = prefix.replace("-", "").lower()
        if not _HEX_PREFIX_RE.fullmatch(digits):
            return []
        async with self._db.session() as session:
            result = await session.execute(
                select(Schedule)
                .where(Schedule.agent_id == self._agent_id)
                .where(Schedule.active.is_(True))
                .where(func.replace(cast(Schedule.id, String), "-", "").startswith(digits, autoescape=True))
                .order_by(Schedule.created_at.desc())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def list_with_metadata_key(self, key: str, *, state_not: str | None = None) -> list[Schedule]:
        """This agent's schedules (active or not) whose metadata has ``key``.

        With ``state_not``, rows whose ``metadata[key]["state"]`` equals it are left out in SQL; a record
        with no state, or one that is not a dict, stays in the result.
        """
        q = select(Schedule).where(Schedule.agent_id == self._agent_id, Schedule.metadata_.has_key(key))
        if state_not is not None:
            state = Schedule.metadata_[key]["state"].astext
            q = q.where(or_(state.is_(None), state != state_not))
        async with self._db.session() as session:
            return list((await session.execute(q.order_by(Schedule.created_at))).scalars().all())

    async def list(self, active_only: bool = True, limit: int = 20) -> list[Schedule]:
        """List schedules, optionally filtered to active only."""
        async with self._db.session() as session:
            q = (
                select(Schedule)
                .where(Schedule.agent_id == self._agent_id)
                .order_by(Schedule.created_at.desc())
                .limit(limit)
            )
            if active_only:
                q = q.where(Schedule.active.is_(True))
            result = await session.execute(q)
            return list(result.scalars().all())
