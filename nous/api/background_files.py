"""F127: a file that background work sent to Telegram also appears in the companion's Updates.

The copy goes into the chat file store, linked to one message per run that no page of the chat shows (role ``result``,
status ``deleted``). ``GET /updates/{id}`` adds the files of a run to its result. A run without a result of its own
gets one Updates row, without an alert: Telegram has announced the file already. So does a run that ended without the
result it should have written (``show_left_over``).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nous.api import chat_files
from nous.api.execution_context import ExecutionContext
from nous.api.owner_chat import _clean
from nous.brain import continuation, intentions
from nous.dag.store import TERMINAL_DAG_STATUSES
from nous.heart.owner_updates import FILES_KEY, title_of
from nous.storage.models import ChatMessage, ExecutionDAG, GoalSession, Intention, OwnerUpdate, Subtask

logger = logging.getLogger(__name__)

_MAX_HOPS = 10  # from a run to the schedule that fired it, to the work that made the schedule, and so on
_TITLE_NAME = 60
_CHECK_SECONDS = 900
_RESULT_WAIT = timedelta(hours=1)  # an ended run may still be writing its result
_LOOK_BACK = timedelta(days=30)
_unreadable_keys: set[str] = set()  # warn once per key for the life of the process


def _run(ctx: ExecutionContext) -> str | None:
    if ctx.dag_id:
        return f"dag:{ctx.dag_id}"
    if ctx.subtask_id:
        return f"subtask:{ctx.subtask_id}"
    run = ctx.run_id or ctx.session_id
    return f"session:{run}" if run else None


def _names(parts: list[dict[str, Any]]) -> list[str]:
    return [" ".join(part["name"].split()) for part in parts]


class BackgroundFiles:
    def __init__(self, chat: Any) -> None:
        self._chat = chat
        self._agent = chat._settings.agent_id
        self._one = asyncio.Lock()  # two files of one run change the same rows
        self._tasks: set[asyncio.Task] = set()

    def keep(self, ctx: ExecutionContext, name: str, data: bytes, caption: str | None, chat: str) -> None:
        """Keep a copy of a file that Telegram has accepted for ``chat``. The send neither waits for it nor hears of a
        failure."""
        if not self._chat.enabled:
            return
        task = asyncio.create_task(self._keep(ctx, name, data, caption, chat), name="background-file")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def start(self) -> None:
        task = asyncio.create_task(self._watch(), name="background-files-left-over")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _watch(self) -> None:
        while True:
            try:
                await self.show_left_over()
            except Exception as exc:
                logger.warning("Could not look for files without a result (%s)", type(exc).__name__)
            await asyncio.sleep(_CHECK_SECONDS)

    async def show_left_over(self) -> None:
        """Give the files of a run that ended without writing its result one quiet Updates row."""
        if not self._chat.enabled:
            return
        now = datetime.now(UTC)
        run = func.substr(ChatMessage.client_key, len(FILES_KEY) + 1)
        shown = (
            select(OwnerUpdate.id)
            .where(
                OwnerUpdate.agent_id == self._agent,
                or_(
                    OwnerUpdate.source_key.in_([ChatMessage.client_key, run]),
                    OwnerUpdate.source_key.startswith(run + ":"),
                ),
            )
            .exists()
        )
        async with self._chat._db.session() as s:
            left = await s.execute(
                select(ChatMessage.id, ChatMessage.client_key).where(
                    ChatMessage.agent_id == self._agent,
                    ChatMessage.origin == "background",
                    ChatMessage.client_key.startswith(FILES_KEY),
                    ChatMessage.created_at > now - _LOOK_BACK,
                    ~shown,
                )
            )
            for message_id, key in left.all():
                try:
                    _, kind, run_id, *retry = key.split(":")
                    if kind not in ("dag", "subtask"):
                        continue
                    run_id = UUID(run_id)
                except ValueError:
                    if key not in _unreadable_keys:
                        _unreadable_keys.add(key)
                        logger.warning("Skipped the files of a run whose key cannot be read")
                    continue
                model = ExecutionDAG if kind == "dag" else Subtask
                work = await s.scalar(select(model).where(model.agent_id == self._agent, model.id == run_id))
                if work is None:
                    continue
                if kind == "dag":
                    name, source, ends = work.name, "Workflow", TERMINAL_DAG_STATUSES
                    retried = bool(retry) and retry[0] != f"g{work.delivery_generation}"
                else:
                    meta = work.metadata_ or {}
                    name = meta.get("schedule_name") or work.task
                    source = "Scheduled task" if meta.get("schedule_id") else "Background task"
                    ends, retried = ("completed", "failed", "cancelled"), False
                ended = work.status in ends and (work.completed_at or work.created_at) < now - _RESULT_WAIT
                if not (ended or retried):
                    continue
                # A result may have arrived since the first read. Check again after taking the same
                # lock as OwnerUpdates._insert, skipping a run whose result is being written now.
                # Commit each run by itself: a result that waits WRITE_TIMEOUT for this lock is not saved.
                locked = await s.scalar(
                    select(ChatMessage.id)
                    .where(ChatMessage.agent_id == self._agent, ChatMessage.id == message_id)
                    .with_for_update(skip_locked=True)
                )
                if not locked:
                    continue
                parts = await s.scalar(
                    select(ChatMessage.parts).where(
                        ChatMessage.agent_id == self._agent, ChatMessage.id == message_id, ~shown
                    )
                )
                if not parts:
                    await s.commit()
                    continue
                prefix = "" if work.status == "cancelled" else "Ended without a result in Updates. "
                s.add(
                    OwnerUpdate(
                        agent_id=self._agent,
                        kind="report",
                        source=source,
                        source_key=key,
                        title=title_of(name, source),
                        body=prefix + "Sent to Telegram: " + ", ".join(_names(parts)),
                    )
                )
                await s.commit()
                self._chat.updates_changed()

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _keep(self, ctx: ExecutionContext, name: str, data: bytes, caption: str | None, chat: str) -> None:
        run, files, file = _run(ctx), self._chat.files, None
        try:
            if run is None:
                return
            if (
                ctx.dag_id
            ):  # each retry of a workflow has a result of its own; read before the wait, during which one may start
                async with self._chat._db.session() as s:
                    generation = await s.scalar(
                        select(ExecutionDAG.delivery_generation).where(
                            ExecutionDAG.agent_id == self._agent, ExecutionDAG.id == ctx.dag_id
                        )
                    )
                run = f"{run}:g{generation or 0}"
            async with self._one:
                async with self._chat._db.session() as s:
                    root = await self._owners_root(s, ctx.root_intention_id, chat)
                    if root is None:
                        return
                    has_result = await self._has_result(s, ctx)
                file = await asyncio.to_thread(
                    files.prepare, None, _clean(name), data, _clean(caption) if caption else None
                )
                seconds = await asyncio.to_thread(files.preview, file) if file.media_type in chat_files.VIDEOS else None
                async with self._chat._db.session() as s:
                    await self._link(s, ctx, FILES_KEY + run, file, seconds, root, has_result)
                    await s.commit()
            self._chat.updates_changed()
        except Exception as exc:
            logger.warning("Could not keep a file of background work (%s)", type(exc).__name__)
            if file is not None:
                await files.discard(file)

    async def _link(self, s, ctx, key, file, seconds, root, has_result) -> None:
        message = await s.scalar(
            select(ChatMessage).where(ChatMessage.agent_id == self._agent, ChatMessage.client_key == key)
        )
        if message is None:
            message = ChatMessage(
                agent_id=self._agent, role="result", origin="background", status="deleted", client_key=key, parts=[]
            )
            s.add(message)
            await s.flush()
        file.message_id = message.id
        s.add(file)
        message.parts = [*message.parts, chat_files.part(file, seconds)]
        if has_result:
            return
        names = _names(message.parts)
        first = names[0] if len(names[0]) <= _TITLE_NAME else names[0][: _TITLE_NAME - 1] + "…"
        title = first + (f" and {len(names) - 1} more" if len(names) > 1 else "")
        body = "Sent to Telegram: " + ", ".join(names)
        row = await s.scalar(
            select(OwnerUpdate).where(OwnerUpdate.agent_id == self._agent, OwnerUpdate.source_key == key)
        )
        if row is None:
            source = _source(ctx, root)
            s.add(
                OwnerUpdate(agent_id=self._agent, kind="report", source=source, source_key=key, title=title, body=body)
            )
        else:
            row.title, row.body, row.read_at = title, body, None

    async def _owners_root(self, s: AsyncSession, root_id: UUID | None, chat: str) -> str | None:
        """``goal`` or ``chat`` when this work certainly comes from the owner: a goal, which only the owner can
        approve, a session of the owner's chat, or a schedule from the owner's private Telegram chat whose file went
        to that chat, so the copy shows nothing new. None for everything else, a guest's session among it."""
        channel = self._chat._channel  # None for a group
        to_owner = channel is not None and channel == f"telegram:{chat}"
        for _ in range(_MAX_HOPS):
            row = root_id and await s.scalar(
                select(Intention).where(Intention.agent_id == self._agent, Intention.id == root_id)
            )
            if not row:
                return None
            if row.root_id != row.id:
                root_id = row.root_id
                continue
            if await s.scalar(
                select(GoalSession.id)
                .where(GoalSession.agent_id == self._agent, GoalSession.root_id == row.id)
                .limit(1)
            ):
                return "goal"
            if to_owner and row.source_kind == intentions.SOURCE_SCHEDULE and row.origin_channel == channel:
                return "chat"
            if row.origin_session_id and await s.scalar(
                select(ChatMessage.id)
                .where(
                    ChatMessage.agent_id == self._agent,
                    ChatMessage.session_id == row.origin_session_id,
                    ChatMessage.role == "user",
                )
                .limit(1)
            ):
                return "chat"
            root_id = row.parent_id  # a run of a schedule is a root of its own, under the schedule's row
        return None

    async def _has_result(self, s: AsyncSession, ctx: ExecutionContext) -> bool:
        """Whether the run itself writes an update when it ends (SubtaskWorkerPool, DAGResultDelivery)."""
        settings = self._chat._settings
        if ctx.dag_id:
            source = intentions.SOURCE_DAG, ctx.dag_id
            tells = settings.dag_delivery_telegram_enabled
        elif ctx.subtask_id:
            source = intentions.SOURCE_SUBTASK, ctx.subtask_id
            tells = await s.scalar(
                select(Subtask.notify).where(Subtask.agent_id == self._agent, Subtask.id == ctx.subtask_id)
            )
        else:
            return False
        if not tells:
            return False
        wake = await intentions.wake_policy_for_source(s, self._agent, *source)
        return not (continuation.enabled(settings) and wake == intentions.WAKE_CONTINUE)


def _source(ctx: ExecutionContext, root: str) -> str:
    if root == "goal":
        return "Goal"
    if ctx.kind.startswith("heartbeat"):
        return "Check"
    if ctx.dag_id:
        return "Workflow"
    return "Scheduled task" if ctx.schedule_id else "Background task"
