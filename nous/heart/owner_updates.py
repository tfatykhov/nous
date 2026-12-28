"""Private background messages for the owner. Inbox consumption never changes read state."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, event, func, select
from sqlalchemy.dialects.postgresql import insert

from nous.brain.continuation import APP_CHANNEL
from nous.storage.models import ChatMessage, Intention, OwnerUpdate

logger = logging.getLogger(__name__)

WRITE_TIMEOUT = 3.0
FILES_KEY = "files:"  # nous/api/background_files.py: the files of one run


def file_keys(source_key: str) -> list[str]:
    """The ``client_key`` of each message that holds the files of the run behind an update (background_files.py)."""
    kind, _, rest = source_key.partition(":")
    if kind == "subtask":  # subtask:<id>:<status>
        return [f"{FILES_KEY}{kind}:{rest.partition(':')[0]}"]
    if kind == "dag":  # dag:<id>:g<generation>; the first files kept, on 2026-12-25, have no generation
        return [FILES_KEY + source_key, f"{FILES_KEY}{kind}:{rest.partition(':')[0]}"]
    return [source_key] if source_key.startswith(FILES_KEY) else []


def plain(text: str) -> str:
    text = re.sub(r"!?\[([^\]]*)\]\([^)]+\)", r"\1", text)
    return " ".join(re.sub(r"(?m)^\s*#{1,6}\s+|\*\*|__|`+", "", text).split())


def title_of(text: str, source: str) -> str:
    first = text.strip().split("\n", 1)[0]
    title = plain(first) or source
    return title if len(title) <= 80 else title[:79].rstrip() + "…"


def check_key(text: str) -> str:
    return f"check:{datetime.now(UTC).date()}:{hashlib.sha256(text.encode()).hexdigest()}"


def mute_telegram(settings: Any, kind: str) -> bool:
    """Only applicable after verifying storage. Warnings still need an audible Telegram alert."""
    return (
        kind != "warning"
        and getattr(settings, "companion_chat_enabled", False) is True
        and settings.companion_updates_telegram is False
    )


class OwnerUpdates:
    def __init__(self, db: Any, settings: Any) -> None:
        self.db = db
        self.settings = settings
        self.chat = None
        self.push = None
        self._tasks: set[asyncio.Task] = set()
        # The inbox writer only has the caller's session. Bind to this pool, never to a process global.
        db.session_factory.configure(info={"owner_updates": self})
        if settings.a2ui_push_enabled:
            from nous.heartbeat.quiet_hours import quiet_hours_end

            startup = datetime.now(UTC)
            end = quiet_hours_end(settings, startup)
            if end > startup:
                self._track(self._resume_reports(startup, end))

    async def _resume_reports(self, startup: datetime, end: datetime) -> None:
        if not self.settings.companion_chat_enabled:
            return
        # The live path owns everything from startup on. Never replay a previous quiet window.
        start = startup.replace(hour=self.settings.heartbeat_quiet_start, minute=0, second=0, microsecond=0)
        if start > startup:
            start -= timedelta(days=1)
        await asyncio.sleep((end - datetime.now(UTC)).total_seconds())
        if not self.push or not self.settings.companion_chat_enabled:
            return
        try:
            async with self.db.session() as s:
                ids = await s.scalars(
                    select(OwnerUpdate.id).where(
                        OwnerUpdate.agent_id == self.settings.agent_id,
                        OwnerUpdate.kind == "report",
                        OwnerUpdate.created_at >= start,
                        OwnerUpdate.created_at < startup,
                        OwnerUpdate.read_at.is_(None),
                        ~OwnerUpdate.source_key.startswith(FILES_KEY),  # these never alert
                    )
                )
            for update_id in ids:
                await self.push.notify_update(update_id, "report")
        except Exception as exc:
            logger.warning("Could not resume report alerts (%s)", type(exc).__name__)

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _insert(self, s, key, source, title, body, kind, session_id):
        agent = self.settings.agent_id
        from_chat = bool(session_id) and bool(
            await s.scalar(
                select(ChatMessage.id)
                .where(ChatMessage.agent_id == agent, ChatMessage.session_id == session_id, ChatMessage.role == "user")
                .limit(1)
            )
        )
        if from_chat and kind == "report":
            kind = "result"
        if key.startswith(("subtask:", "dag:")):
            # Serialize with the sweep on the hidden message. Retire only the file notice.
            # The result gets its own ID so delayed reads of the notice cannot dismiss it.
            keys = file_keys(key)
            held = await s.scalar(
                select(ChatMessage.id)
                .where(ChatMessage.agent_id == agent, ChatMessage.client_key.in_(keys))
                .order_by(ChatMessage.id)
                .with_for_update()
            )
            if held is not None:
                await s.execute(
                    delete(OwnerUpdate).where(OwnerUpdate.agent_id == agent, OwnerUpdate.source_key.in_(keys))
                )
        update_id = await s.scalar(
            insert(OwnerUpdate)
            .values(
                agent_id=agent,
                source_key=key,
                kind=kind,
                source=source,
                title=title_of(title or body, source),
                body=body,
            )
            .on_conflict_do_nothing(index_elements=["agent_id", "source_key"])
            .returning(OwnerUpdate.id)
        )
        return update_id, from_chat

    async def record(
        self, key: str, source: str, title: str, body: str, *, kind: str = "report", session_id: str | None = None,
        distinguish_existing: bool = False, notify: bool = True,
    ) -> bool | None:
        """True for durable storage. With distinguish_existing, return None for a row already present."""
        if not self.settings.companion_chat_enabled:
            return False
        try:
            async with asyncio.timeout(WRITE_TIMEOUT), self.db.session() as s:
                update_id, from_chat = await self._insert(s, key, source, title, body, kind, session_id)
                await s.commit()
        except Exception as exc:
            logger.warning("Could not save an owner update (%s)", type(exc).__name__)
            return False
        if update_id is not None:
            if notify:
                self._committed(update_id, from_chat)
            elif self.chat:
                self.chat.updates_changed()  # the card already owns the alert
        elif distinguish_existing:
            return None  # already durable, do not repeat a notification
        return True

    async def report(self, s, agent_id, row_id, channel, intention_id, title, body, goal_chat=None):
        """Mirror a public-to-owner REPORT in its own savepoint inside the inbox transaction."""
        if not self.settings.companion_chat_enabled or agent_id != self.settings.agent_id:
            return
        chat = goal_chat
        if not chat and channel and channel.startswith(APP_CHANNEL):
            chat = channel.removeprefix(APP_CHANNEL) or None
        elif not chat and channel != f"telegram:{str(self.settings.telegram_chat_id or '').strip()}":
            return
        try:
            async with s.begin_nested():
                # Cancelling Python during a query can invalidate the shared inbox connection.
                # Let Postgres cancel just the blocked statement and roll back this savepoint.
                previous = await s.scalar(select(func.current_setting("statement_timeout")))
                await s.scalar(select(func.set_config("statement_timeout", str(int(1000 * WRITE_TIMEOUT)), True)))
                session_id = chat
                source = "Goal"
                if intention_id is not None:
                    source = "Background task"
                    root_id = (
                        select(Intention.root_id)
                        .where(Intention.agent_id == agent_id, Intention.id == intention_id)
                        .scalar_subquery()
                    )
                    root = await s.scalar(
                        select(Intention).where(Intention.agent_id == agent_id, Intention.id == root_id)
                    )
                    if root:
                        source = {"dag": "Workflow", "schedule": "Scheduled task"}.get(root.source_kind, source)
                        if root.source_kind != "schedule" and root.origin_kind == "interactive":
                            session_id = root.origin_session_id
                update_id, from_chat = await self._insert(
                    s, f"inbox:{row_id}", source, title, body, "report", session_id
                )
                await s.scalar(select(func.set_config("statement_timeout", previous, True)))
            if update_id is not None:
                # Releasing a SAVEPOINT also fires after_commit. Only the outer commit makes the row visible.
                outer = s.sync_session.get_transaction()

                @event.listens_for(s.sync_session, "after_commit")
                def committed(session):
                    if not session.in_nested_transaction() and session.get_transaction() is outer:
                        self._committed(update_id, from_chat)
        except Exception as exc:
            logger.warning("Could not mirror a report (%s)", type(exc).__name__)

    def _committed(self, update_id: int, from_chat: bool) -> None:
        self._track(self._announce(update_id, from_chat))

    def _track(self, work) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _announce(self, update_id: int, from_chat: bool) -> None:
        try:
            async with self.db.session() as s:
                row = await s.scalar(
                    select(OwnerUpdate).where(
                        OwnerUpdate.id == update_id, OwnerUpdate.agent_id == self.settings.agent_id
                    )
                )
            if row is None or not self.settings.companion_chat_enabled:
                return
            if self.chat:
                self.chat.updates_changed()
                if from_chat:
                    await self.chat.result(row)
            if self.push:
                await self.push.notify_update(row.id, row.kind)
        except Exception as exc:
            logger.warning("Could not announce an owner update (%s)", type(exc).__name__)
