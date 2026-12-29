"""F127: the owner's one chat with Nous, shared by Telegram and the companion app.

While ``companion_chat_enabled`` is on, the owner's private Telegram chat and the companion app are one conversation:
the server picks the session both use, and every message is kept in ``heart.chat_messages`` (migration 160). Off, the
chat routes behave as without it, no new message is kept, and the ``/conversation`` routes answer 404.

The session is not stored apart: it is that of the newest message since the last "new chat" whose reply is still
running or that changed within the idle timeout. Turns of one session run one at a time, in the order they came, on
the runner's own session lock.

A turn started in the app is a task of the server: closing the page does not end it, the owner's Stop does. Only a
caller with the owner's or the login proxy's secret, or the token of a paired phone the owner has allowed, takes part
in the ``/conversation`` routes (``OwnerGuard.protect_chat``); a phone's turn runs exactly as the owner's own. Any
other caller of the chat routes that names the owner's chat or one of its sessions gets a new session of its own.

Parts are only added at the end of a message and keep their position, so a client can use the position as the part's
identity (the last text part grows).
"""

from __future__ import annotations

import asyncio
import calendar
import contextlib
import json
import logging
import os
import re
import stat
import time
import unicodedata
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import unquote
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import String, case, cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from nous.api import chat_card, chat_chart, chat_files, chat_history, chat_media, chat_screens, chat_search
from nous.api.anthropic_client import StreamEvent
from nous.api.chat_screens import Screens
from nous.api.chat_spoken import pieces, ready
from nous.api.chat_steps import Steps, activity_name, interrupted, with_failures
from nous.api.chat_voice import Voice
from nous.api.execution_context import ChatDelivery, mail_update
from nous.api.media_previews import MediaPreviews
from nous.api.models import Attachment
from nous.api.next_steps import STEP_MAX_CHARS
from nous.api.owner_guard import CHAT, DEVICE_TOKEN_UNCHECKED, OWNER, Caller, OwnerGuard
from nous.brain.continuation import APP_CHANNEL
from nous.heart.owner_updates import FILES_KEY, file_keys, plain
from nous.heart.result_inbox import derive_channel
from nous.storage.models import A2uiSurface, ChatFile, ChatMessage, OwnerUpdate
from nous.tables_to_lists import tables_to_lists

logger = logging.getLogger(__name__)

TEXT_MAX_CHARS = 32_000
WAITING_MAX = 4  # replies the app may have running or waiting
PAGE_MAX = 100
WAIT_SECONDS = 20.0  # how long a read waits for a change
GATHER_SECONDS = 0.3  # how long it then gathers more, so a fast reply is a few reads a second
GATHER_MAX_SECONDS = 2.0  # the longest it gathers, from GATHER_MAX_CHARS of running text: a long reply is read less
GATHER_MAX_CHARS = 30_000
SAVE_SECONDS = 5.0  # how often a running reply is saved
SAVE_AGAIN_SECONDS = (1.0, 5.0)  # the pauses before the last save of a reply is tried again
KEEP_DAYS = 365
CLOSING_SECONDS = 60  # a session this close to its idle timeout is left to end
CLOSE_SECONDS = 10.0  # how long a stopping server waits for the app's turns to be saved
ID_MAX = 2**63 - 1

# What the Telegram bot itself answers. In the app they would reach the model as if it could run them.
_BOT_COMMAND = re.compile(
    r"/(start|debug|identity|goal|approve|reject|answer|cancel_intention|drop|done)(@\w+)?(\s|$)", re.IGNORECASE
)

# The id of a run with pictures (a browser run, or a row of a computer's) and the number of one of them, as an address
# names them.
_RUN = re.compile(r"(screen-)?[0-9a-f]{12}")
_VIEW = re.compile(r"[1-9][0-9]?")


@dataclass
class Turn:
    """One reply being made. ``id`` is its row."""

    id: int
    origin: str
    session_id: str
    device_id: Any = None  # the paired phone that sent it: taking its permission back ends the reply
    parts: list[dict[str, Any]] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    about: OwnerUpdate | None = None
    steps: Steps = field(default_factory=Steps)
    activity: str = "waiting"
    tool: str = ""
    new_paragraph: bool = False
    saved_at: float = field(default_factory=time.monotonic)
    task: asyncio.Task[None] | None = None
    begun: bool = False  # its task has made its first step
    cut: bool = False  # it is to end now
    stopped: bool = False  # by the owner
    finished: bool = False  # its end is being saved
    card_shown: bool = False
    media_shown: int = 0
    pending_preview: dict | None = None
    page_title: str | None = None
    suggested: bool = False  # the owner chose words suggested by Nous
    next: list[str] = field(default_factory=list)  # the next steps this reply offers
    file_shown: bool = False  # the current send already placed a part in the reply
    saving: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False, compare=False)

    def write(self, text: str) -> None:
        if not text:
            return
        if self.parts and self.parts[-1]["type"] == "text":
            self.parts[-1]["text"] += ("\n\n" if self.new_paragraph else "") + text
        else:
            self.parts.append({"type": "text", "text": text})
        self.new_paragraph = False


class Entry(NamedTuple):
    """What a call of ``/chat`` or ``/chat/stream`` runs with. ``turn``: its reply in the owner's chat, else None."""

    session_id: Any
    channel: str | None
    turn: Turn | None


class NotSaved(Exception):
    """The message could not be stored, so its turn was not started."""


class Refused(Exception):
    """The phone that called does not hold ``chat`` now. ``answer`` is what it is told. ``denied``: it was refused,
    rather than not looked up because of a fault."""

    def __init__(self, answer: JSONResponse, denied: bool) -> None:
        self.answer = answer
        self.denied = denied


class Busy(Exception):
    """The app has as many replies running or waiting as it may."""


class CardError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class BadId(Exception):
    """A client or upload id that cannot be used. The text says why."""


def _clean(text: str) -> str:
    """``text`` without what neither Postgres nor an answer can hold: a NUL and half of a surrogate pair. Two halves
    that arrived one after the other become their character."""
    return text.replace("\x00", "").encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _text(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": _clean(text)}]


class OwnerChat:
    def __init__(
        self,
        *,
        database: Any,
        settings: Any,
        runner: Any,
        guard: OwnerGuard,
        surfaces: Any | None = None,
        push: Any | None = None,
    ) -> None:
        self._db = database
        self._settings = settings
        self.peers = None
        self.files = chat_files.ChatFiles(database, settings.agent_id)
        self.previews = MediaPreviews(self.files)
        self._runner = runner
        self._guard = guard
        self.voice = Voice(database, settings, self.spoken_parts)
        self._surfaces = surfaces
        self._push = push
        self._listening = False
        self._no_secret_logged = False
        # Held while a message is stored and while a page is read: the session is picked once, a page never holds a
        # running reply this process does not know, and ids become visible in rising order (a client asks only for
        # ids above those it has). Every insert into the table must hold it.
        self._accept = asyncio.Lock()
        self._turns: dict[int, Turn] = {}
        self._closing: set[asyncio.Task[Any]] = set()
        self._epoch = uuid4().hex[:8]
        self._count = 0
        self._updates_count = 0
        self._page_revision = 0
        self._changed = asyncio.Event()

    # ---- who and where ---------------------------------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self._settings.companion_chat_enabled is True

    @property
    def _owner_id(self) -> str | None:
        """The owner's private Telegram chat, whose id is the owner's user id. None for a group or no chat."""
        value = str(self._settings.telegram_chat_id or "").strip()
        return value if value.isdigit() else None

    @property
    def _channel(self) -> str:
        return f"telegram:{self._owner_id}" if self._owner_id else APP_CHANNEL

    async def admit(
        self, request: Request, body: dict[str, Any], message: str, attachments: list[Attachment] | None = None
    ) -> Entry:
        """The session, the channel and, for the owner's own Telegram message, the reply a chat call runs with."""
        session_id = body.get("session_id") or str(uuid4())
        channel = derive_channel(body, self._settings.telegram_chat_id)
        if not self.enabled:
            return Entry(session_id, channel, None)
        ours = channel == self._channel
        if not await self._guard.grants(request, OWNER):
            if ours and not self._no_secret_logged:
                self._no_secret_logged = True
                logger.warning(
                    "a message of the owner's Telegram chat came without the owner's secret, so it is not part of the "
                    "shared chat: set NOUS_OWNER_ROUTE_SECRET for the bot"
                )
            return Entry(await self.guest_session(session_id), None if ours else channel, None)
        if ours and body.get("platform") == "telegram":
            try:
                turn = await self._begin("telegram", message, telegram=attachments)
            except NotSaved:
                turn = None  # the message is still answered, without being kept
            if isinstance(turn, Turn):
                return Entry(turn.session_id, channel, turn)
        return Entry(session_id, channel, None)

    def behind_the_app(self, turn: Turn) -> bool:
        """Whether a reply for the app is still ahead of ``turn`` in its session."""
        return any(
            t.id < turn.id and t.session_id == turn.session_id and t.origin != "telegram" and not t.finished
            for t in self._turns.values()
        )

    async def guest_session(self, session_id: Any) -> Any:
        """``session_id`` for a caller that did not prove the owner: a fresh one if it is one of the owner's chat."""
        return str(uuid4()) if self.enabled and await self._is_ours(session_id) else session_id

    async def may_end(self, request: Request, session_id: str) -> bool:
        """Whether this caller may end the session: one of the owner's chat only with the owner's proof."""
        if not self.enabled or await self._guard.grants(request, OWNER):
            return True
        return not await self._is_ours(session_id)

    async def _is_ours(self, session_id: Any) -> bool:
        """Whether the owner's chat has used the session. Yes when that cannot be read."""
        try:
            async with self._db.session() as s:
                found = await s.execute(
                    select(ChatMessage.id).where(self._mine, ChatMessage.session_id == str(session_id)).limit(1)
                )
                return found.first() is not None
        except Exception as exc:
            logger.warning("the owner's chat could not be read (%s)", type(exc).__name__)
            return True

    @property
    def _mine(self) -> Any:
        return ChatMessage.agent_id == self._settings.agent_id

    # ---- a turn ----------------------------------------------------------------------------------------------------

    async def result(self, row: OwnerUpdate) -> None:
        """A link in the thread, never a turn or a session boundary."""
        label = "Did not finish" if row.kind == "warning" else "Finished"
        await self.background(row.agent_id, f"result:{row.id}", [
            {"type": "text", "text": f"{label}: {row.title}", "update": row.id},
        ])

    async def background(self, agent_id, key, parts, session_id=None):
        """One durable message even when a background push is retried after the chat turn ended."""
        async with self._accept, self._db.session() as s:
            if not self.enabled or agent_id != self._settings.agent_id:
                return
            await s.execute(
                insert(ChatMessage)
                .values(
                    agent_id=agent_id,
                    session_id=session_id,
                    role="assistant" if session_id else "result",
                    status="done",
                    origin="background",
                    client_key=key,
                    parts=parts,
                )
                .on_conflict_do_nothing(index_elements=["agent_id", "client_key"])
            )
            await s.commit()
        self._note_change()

    async def page_reply(self, request: Request, caller: Caller, surface: Any) -> bool:
        """Submit the stored title as suggested text to the current chat, once per approval."""
        text = f"Use a card instead of the page '{surface.title}'."
        phone = caller.device if caller.proof == "device" else None

        async def recheck() -> None:
            if phone is not None and not await self._guard.grants(request, CHAT):
                raise NotSaved

        try:
            await self.send(
                text,
                f"card:page:{surface.surface_id}",
                answer={"type": "text", "text": text, "suggested": True},
                origin="phone" if phone is not None else "companion",
                device_id=phone.id if phone is not None else None,
                recheck=recheck,
            )
        except (Busy, NotSaved):
            return False
        return True

    async def send(
        self,
        text: str,
        client_id: str | None,
        *,
        origin: str = "companion",
        page_version: int | None = None,
        answer: dict | None = None,
        files: list[UUID] | None = None,
        update_id: int | None = None,
        step_of: int | None = None,
        device_id: Any = None,
        recheck: Callable[[], Awaitable[None]] | None = None,
    ) -> int:
        """Start a turn for a message written in the app. The id of its reply; a repeated ``client_id`` gives the
        first one's. ``step_of``: the owner pressed a next step of this reply. ``device_id``: the paired phone it came
        from (``origin`` ``phone``). ``recheck`` is awaited once the message is kept and before its reply takes a step:
        what a reply has done cannot be undone. When it raises, a reply this call has made ends without having run,
        never an earlier one."""
        turn = await self._begin(
            origin, text, client_id, device_id, files=files, update_id=update_id, answer=answer, step_of=step_of,
            page_version=page_version,
        )
        try:
            if recheck is not None:
                await recheck()
        except BaseException:
            if isinstance(turn, Turn):
                self._cut(turn)
            raise
        finally:
            if isinstance(turn, Turn):
                # Also for a reply that is cut: its task saves its end.
                turn.task = asyncio.create_task(self._drive(turn, text), name=f"owner-chat-{turn.id}")
        return turn.id if isinstance(turn, Turn) else turn

    async def _begin(
        self,
        origin: str,
        text: str,
        client_id: str | None = None,
        device_id: Any = None,
        *,
        files: list[UUID] | None = None,
        telegram: list[Attachment] | None = None,
        page_version: int | None = None,
        answer: dict | None = None,
        update_id: int | None = None,
        step_of: int | None = None,
    ) -> Turn | int:
        """Keep the message and open its reply. The id of the reply it already has when ``client_id`` is known."""
        self.listen()
        async with self._accept:
            try:
                async with self._db.session() as s:
                    if client_id is not None and (existing := await self._reply(s, client_id, answer)) is not None:
                        return existing
                    if (
                        origin != "telegram"
                        and sum(t.origin != "telegram" for t in self._turns.values()) >= WAITING_MAX
                    ):
                        raise Busy
                    if page_version is not None:
                        page = answer["page"]
                        card = await s.scalar(
                            select(A2uiSurface).where(
                                A2uiSurface.agent_id == self._settings.agent_id,
                                A2uiSurface.surface_id == page["surface"],
                                A2uiSurface.kind == "page",
                                A2uiSurface.status == "live",
                            ).with_for_update()
                        )
                        frame = card.components[0] if card and card.components else {}
                        if (not self._settings.a2ui_page_cards_enabled or frame.get("version") != page_version
                                or frame.get("asks") is not True):
                            raise CardError(404, "PAGE_UNAVAILABLE", "This page is unavailable.")
                        page["title"] = " ".join(card.title.split())
                    current = await self._current_session(s)
                    if step_of is not None:
                        await self._check_step(s, step_of, text, current)
                    session_id = current or str(uuid4())
                    row = {"agent_id": self._settings.agent_id, "origin": origin, "session_id": session_id}
                    parts = [answer] if answer else _text(text) if text else []
                    asked = ChatMessage(role="user", parts=parts, client_key=client_id, **row)
                    about = await self._about(s, current, update_id)
                    if update_id is not None:
                        if about is None:
                            raise BadId("This update is unavailable.")
                        asked.parts.insert(0, {"type": "about", "text": f"About: {about.title}", "update": about.id})
                    s.add(asked)
                    try:
                        await s.flush()
                    except IntegrityError:
                        # A second server may have won the unique (agent, client key) insert.
                        await s.rollback()
                        if answer and (existing := await self._reply(s, client_id, answer)) is not None:
                            return existing
                        raise
                    attachments = await self.files.claim(s, asked, files) if files else []
                    if telegram:
                        await self.files.keep_telegram(s, asked, telegram)
                    reply = ChatMessage(role="assistant", status="running", reply_to=asked.id, **row)
                    s.add(reply)
                    await s.flush()
                    turn = Turn(
                        id=reply.id,
                        origin=origin,
                        session_id=session_id,
                        device_id=device_id,
                        attachments=attachments,
                        about=about,
                        page_title=answer["page"]["title"] if page_version is not None else None,
                        suggested=step_of is not None or bool(answer and answer.get("suggested")),
                    )
                    turn.steps.mail = mail_update(about)
                    await s.commit()
            except (Busy, BadId, CardError, chat_files.UploadError):
                raise
            except Exception as exc:
                # The class only: a database error's text can carry the message.
                logger.warning("a message of the owner's chat could not be saved (%s)", type(exc).__name__)
                raise NotSaved from None
            self._turns[turn.id] = turn
        self._note_change()
        return turn

    async def card_answer(self, data: dict) -> tuple[str, dict]:
        message_id = data["message"]
        turn = self._turns.get(message_id)
        if turn:
            parts = turn.parts
        else:
            try:
                async with self._db.session() as s:
                    parts = await s.scalar(
                        select(ChatMessage.parts).where(
                            self._mine,
                            ChatMessage.id == message_id,
                            ChatMessage.role == "assistant",
                            ChatMessage.status != "deleted",
                        )
                    )
            except Exception:
                raise NotSaved from None
        card = next((p for p in parts or [] if p["type"] == "card" and p["id"] == data.get("id")), None)
        if not card:
            raise CardError(404, "NO_CARD", "This card is unavailable.")
        if chat_card.expired(card):
            raise CardError(409, "CARD_CLOSED", "No longer open.")
        try:
            answer = chat_card.answer(card, data)
        except ValueError as exc:
            raise BadId(str(exc)) from None
        answer["text"] = _clean(answer["text"])
        return "card:" + card["id"], answer

    async def _check_step(self, s: AsyncSession, reply_id: int, words: str, current: str | None) -> None:
        """``CardError`` unless ``words`` are a step this reply offers and nothing came after it in this session."""
        query = select(ChatMessage).where(self._mine, ChatMessage.status != "deleted")
        last = await s.scalar(query.order_by(ChatMessage.id.desc()).limit(1))
        if (
            last is None
            or (last.id, last.role, last.status) != (reply_id, "assistant", "done")
            or last.session_id != current
            or words not in _steps_of(last.parts)
        ):
            raise CardError(409, "STEP_GONE", "This step is no longer open. Send it if you still want it.")

    async def _reply(self, s: AsyncSession, key: str, answer: dict | None) -> int | None:
        asked_id = await self._known(s, key, "user", answer)
        if asked_id is None:
            return None
        query = select(ChatMessage.id).where(self._mine, ChatMessage.id > asked_id, ChatMessage.reply_to == asked_id)
        return await s.scalar(query.order_by(ChatMessage.id).limit(1))

    async def _about(self, s: AsyncSession, session_id: str | None, update_id: int | None) -> OwnerUpdate | None:
        """Only an explicit choice starts a three-message window. A follow-up never extends it."""
        if update_id is None and session_id:
            recent = await s.scalars(
                select(ChatMessage.parts)
                .where(self._mine, ChatMessage.session_id == session_id, ChatMessage.role == "user")
                .order_by(ChatMessage.id.desc())
                .limit(3)
            )
            for parts in recent:
                if parts and parts[0]["type"] == "about":
                    update_id = parts[0]["update"]
                    break
        if update_id is None:
            return None
        return await s.scalar(
            select(OwnerUpdate).where(OwnerUpdate.agent_id == self._settings.agent_id, OwnerUpdate.id == update_id)
        )

    async def _known(self, s: AsyncSession, client_id: str | None, role: str, answer: dict | None = None) -> int | None:
        """The id of the row that an earlier call with ``client_id`` made. ``BadId`` when that row has another role."""
        if client_id is None:
            return None
        query = select(ChatMessage.id, ChatMessage.role, ChatMessage.parts).where(
            self._mine, ChatMessage.client_key == client_id
        )
        found = (await s.execute(query)).first()
        if found and found.role != role:
            raise BadId("This client_id was already used for something else.")
        if found and answer and "page" in answer and len(found.parts) == 1:
            # A retry can arrive after the card changed. Match the original words and surface.
            original = found.parts[0]
            if (original.get("page", {}).get("surface") == answer["page"]["surface"]
                    and original.get("text") == answer["text"]):
                return found.id
        if found and answer and found.parts != [answer]:
            if client_id.startswith("next:"):
                raise CardError(409, "STEP_TAKEN", "You already chose the other step.")
            raise CardError(409, "CARD_ANSWERED", "This card was already answered.")
        return found.id if found else None

    async def _current_session(self, s: AsyncSession) -> str | None:
        """The session the next message joins, or None to start one."""
        idle = max(self._settings.session_idle_timeout - CLOSING_SECONDS, 0)
        last_new = select(func.max(ChatMessage.id)).where(self._mine, ChatMessage.role == "new").scalar_subquery()
        found = await s.execute(
            select(ChatMessage.session_id)
            .where(
                self._mine,
                ChatMessage.role.in_(("user", "assistant")),
                ChatMessage.origin != "background",
                ChatMessage.id > func.coalesce(last_new, 0),
                or_(
                    ChatMessage.id.in_(list(self._turns)),
                    ChatMessage.updated_at > datetime.now(UTC) - timedelta(seconds=idle),
                ),
            )
            .order_by(ChatMessage.id.desc())
            .limit(1)
        )
        return found.scalar()

    async def _drive(self, turn: Turn, text: str) -> None:
        turn.begun = True
        if turn.cut:
            await self.finish(turn, "interrupted")
            return
        try:
            if (
                self.peers and turn.origin == "phone" and not turn.suggested and not turn.attachments
                and text.split(maxsplit=1)[:1] in (["/between"], ["/answer"])
            ):
                await self.finish(turn, "done", await self.peers.phone(text))
                return
            stream = self._runner.stream_chat(
                turn.session_id,
                text or self._settings.attachments_default_prompt,
                platform="companion",
                **({"about": turn.about} if turn.about is not None else {}),
                **({"attachments": turn.attachments} if turn.attachments else {}),
                **({"suggested_step": True} if turn.suggested else {}),
                **({"page_title": turn.page_title} if turn.page_title is not None else {}),
                extra_tools=self._tools(turn),
                chat_delivery=self.delivery(turn),
                user_id=self._owner_id or "owner",
                channel=self._channel,
            )
            async for _event in self.follow(turn, stream):
                pass
        except Exception as exc:
            logger.error("a turn of the companion chat failed (%s)", type(exc).__name__)
        finally:
            await self.finish(turn, "failed")  # only for a stream that never ran: follow has ended any other

    def delivery(self, turn: Turn, *, streaming: bool = True) -> ChatDelivery:
        """Only the admitted turn can publish a file. Save the row and the part in one transaction."""

        async def save(name: str, data: bytes, caption: str | None) -> str | None:
            try:
                row = await asyncio.to_thread(
                    self.files.prepare, turn.id, _clean(name), data, _clean(caption) if caption else None
                )
                seconds = None
                if row.media_type in chat_files.VIDEOS:
                    seconds = await asyncio.to_thread(self.files.preview, row)
                if not turn.finished and await self._save(turn, "running", file=row, seconds=seconds):
                    turn.file_shown = turn.new_paragraph = True
                    self._note_change()
                    return str(row.id)
                await self.files.discard(row)
            except Exception as exc:
                logger.warning("Could not save an owner chat attachment (%s)", type(exc).__name__)
            if not streaming and not turn.finished:  # a Telegram call without a tool_end event
                turn.write(f"Sent to Telegram: {name}")
                turn.new_paragraph = True
            return None

        def view(run: str, count: int, size: tuple[int, int] | None = None) -> None:
            if turn.steps.view(run, count, size):
                self._note_change()

        if turn.origin == "telegram":
            return ChatDelivery(False, save, owner_turn=turn.id)

        def place(previous: str | None) -> str | None:
            run = turn.steps.computer(previous)
            if run:
                self._note_change()  # The live label changes before the first picture arrives.
            return run

        screens = Screens(self._screens, place, view, lambda: not turn.finished)

        async def picture(url: str) -> bool:
            turn.pending_preview = await self.previews.picture(url)
            return turn.pending_preview is not None

        return ChatDelivery(True, save, view, screens, picture, owner_turn=turn.id)

    def telegram_tools(self, turn: Turn, *, streaming: bool) -> dict[str, tuple[dict, Any]]:
        """Only an admitted chat turn supplies these tools. POST /chat has no event stream to follow."""

        return self._tools(turn, streaming=streaming)

    def _tools(self, turn: Turn, *, streaming: bool = True) -> dict[str, tuple[dict, Any]]:
        telegram = turn.origin == "telegram"

        async def show_chart(**data: Any) -> tuple[str, bool]:
            if not streaming:
                await self._take(turn, StreamEvent(type="tool_run", tool_name="show_chart"))
            text, failed = chat_chart.result(data, "telegram")
            if not streaming:
                await self._take(
                    turn, StreamEvent(type="tool_end", tool_name="show_chart", tool_input=data, is_error=failed)
                )
            return text, failed

        async def ask_with_card(**data: Any) -> tuple[str, bool]:
            if turn.card_shown:
                return "Ask with only one card in a reply.", True
            try:
                card = chat_card.normalize(data)
            except ValueError as exc:
                return str(exc), True
            turn.card_shown = True
            if telegram:
                return chat_card.lines(card), False
            return "Shown. The owner's answer comes as their next message.", False

        async def show_web_media(**data: Any) -> tuple[str, bool]:
            if turn.media_shown >= 6:
                return "Show at most six pictures or videos in one reply.", True
            try:
                media = chat_media.normalize(data)
            except ValueError as exc:
                return str(exc), True
            turn.pending_preview = None
            turn.media_shown += 1
            return (chat_media.lines(media) if telegram else "Shown."), False

        extra = {}
        if self.enabled and not turn.suggested and getattr(self._settings, "subtask_hardening_enabled", False):
            from nous.api.helper_messages import message_tool

            extra["message_helper"] = message_tool(self._db, self._settings, self._runner, turn)
        if (self.enabled and getattr(self._settings, "goals_enabled", False) and not turn.suggested
                and (self._surfaces if not telegram else self._owner_id and self._settings.telegram_bot_token)):
            from nous.goals import chat_drafts

            extra["prepare_goal"] = chat_drafts.tool(self._db, self._settings, self._surfaces, turn)
            extra["pass_goal_note"] = chat_drafts.note_tool(self._db, self._settings, turn)
        return {
            **extra,
            "show_web_media": (chat_media.SCHEMA, show_web_media),
            "show_chart": (chat_chart.SCHEMA, show_chart if telegram else chat_chart.for_app),
            "ask_with_card": (chat_card.SCHEMA, ask_with_card),
        }

    async def follow(self, turn: Turn, stream: AsyncGenerator[Any, None]) -> AsyncGenerator[Any, None]:
        """The events of ``stream`` as they are, while the reply they make is kept."""
        status, cancelled = "interrupted", False
        try:
            async for event in stream:
                # stream_chat takes a cancel as its end and still yields "done", so the task is asked.
                task = asyncio.current_task()
                cancelled = cancelled or (task is not None and task.cancelling() > 0)
                await self._take(turn, event)
                if event.type == "error":
                    status = "failed"  # the model failed; the stream ends after it as if all were well
                elif event.type == "done" and not cancelled:
                    status = "done"
                yield event
            if status == "interrupted" and not cancelled:
                status = "done"
        except Exception:
            status = "failed"
            raise
        finally:
            try:
                await stream.aclose()
            finally:
                await asyncio.shield(self.finish(turn, status))

    async def _take(self, turn: Turn, event: Any) -> None:
        # A tool can run long, so the text before it is saved as it starts: once, not for each of several in a row.
        text_ends = event.type == "tool_start" and not turn.new_paragraph
        reason = _clean(event.reason) if event.type == "tool_run" and event.reason else None
        progress = turn.steps.take(event, reason)
        changed = True
        if event.type == "error" and getattr(event, "failure", None) in ("plan", "context"):
            turn.new_paragraph = True
            turn.write(event.text)
        elif event.type in ("text_delta", "text"):  # "text" is a censor's refusal
            turn.write(event.text)
            turn.activity = "writing"
        elif event.type == "tool_start":
            turn.activity, turn.tool, turn.new_paragraph = "tool", activity_name(event.tool_name), True
        elif event.type == "tool_end" and event.tool_name == "show_chart" and not event.is_error:
            turn.parts.append(chat_chart.part(chat_chart.normalize(event.tool_input)))
            turn.new_paragraph = True
            text_ends = True
        elif (
            event.type == "tool_end"
            and event.tool_name in ("ask_with_card", "show_web_media")
            and not event.is_error
            and turn.origin != "telegram"
        ):
            make = chat_card.part if event.tool_name == "ask_with_card" else chat_media.normalize
            part = make(event.tool_input)
            if part.get("kind") == "picture" and turn.pending_preview:
                part["preview"] = turn.pending_preview
                turn.pending_preview = None
            turn.parts.append(part)
            turn.new_paragraph = text_ends = True
        elif event.type == "tool_run" and event.tool_name == "send_file":
            turn.file_shown = False
            changed = False
        elif (
            event.type == "tool_end"
            and event.tool_name == "send_file"
            and not event.is_error
            and not turn.file_shown
            and event.tool_input.get("file_path")
        ):
            turn.write(f"Sent to Telegram: {os.path.basename(str(event.tool_input['file_path']))}")
            turn.new_paragraph = True
            text_ends = True  # saved at once, as the text before a tool is
        elif event.type == "next_steps":
            turn.next, changed = event.text.split("\n"), False
        elif event.type in ("work_start", "tool_run"):
            changed = False  # internal events leave the legacy activity alone
        elif event.type in ("thinking_start", "redacted_thinking") or turn.activity == "waiting":
            turn.activity = "thinking"
        else:
            changed = False
        if changed or progress:
            self._note_change()
        # On every event, also a keepalive: a long tool call must not leave the text before it unsaved.
        if (turn.parts or turn.steps.items) and (
            text_ends or (event.type == "tool_run" and progress) or time.monotonic() - turn.saved_at > SAVE_SECONDS
        ):
            turn.saved_at = time.monotonic()
            await self._save(turn, "running")

    async def finish(self, turn: Turn, status: str, text: str = "") -> None:
        """End the reply. A second call does nothing."""
        if turn.finished:
            return
        turn.finished = True
        turn.steps.finish(broken_off=status != "done")
        turn.write(text)
        if status == "done":
            last = next((part for part in reversed(turn.parts) if part["type"] == "text"), None)
            if turn.next and last and not turn.card_shown:  # a question in the reply comes first
                last["next"] = turn.next
        if status == "interrupted" and turn.stopped:
            status = "stopped"
        try:
            for pause in SAVE_AGAIN_SECONDS:
                if saved := await self._save(turn, status):
                    break
                await asyncio.sleep(pause)  # it still reads as running, with all its text
            else:
                saved = await self._save(turn, status)
            # Only a phone's reply has a device. One that was cut was stopped, or its phone or the server went away.
            if saved and self._push and turn.device_id is not None and status in ("done", "failed") and not turn.cut:
                self._track(self._alert(turn, status), "owner-chat-alert")
        finally:  # also when the caller is cancelled here: no reply may stay open
            self._turns.pop(turn.id, None)
            self._note_change()

    async def _alert(self, turn: Turn, status: str) -> None:
        try:
            await self._push.notify_reply(turn.id, status, turn.device_id)
        except Exception as exc:
            logger.warning("the alert for a reply could not be sent (%s)", type(exc).__name__)

    def _track(self, work: Coroutine[Any, Any, None], name: str) -> None:
        """Run ``work`` beside the chat, until ``close`` at the latest."""
        task = asyncio.create_task(work, name=name)
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def _save(self, turn: Turn, status: str, *, file: ChatFile | None = None, seconds: int | None = None) -> bool:
        async with turn.saving:
            return await self._save_locked(turn, status, file=file, seconds=seconds)

    async def _save_locked(
        self, turn: Turn, status: str, *, file: ChatFile | None = None, seconds: int | None = None
    ) -> bool:
        parts = [{**p, "text": _clean(p["text"])} if p["type"] == "text" else p for p in turn.parts]
        try:
            async with self._db.session() as s:
                if file is not None:
                    s.add(file)
                    parts.append(chat_files.part(file, seconds))
                await s.execute(
                    update(ChatMessage)
                    .where(self._mine, ChatMessage.id == turn.id)
                    .values(parts=parts, steps=turn.steps.snapshot(), status=status, updated_at=datetime.now(UTC))
                )
                await s.commit()
                if file is not None:
                    turn.parts.append(parts[-1])
            return True
        except Exception as exc:
            logger.warning("a reply of the owner's chat could not be saved (%s)", type(exc).__name__)
            return False

    def listen(self) -> None:
        """Hear of each card and app pushed or closed, once the surface service is there."""
        if not self._listening and self._surfaces:
            self._surfaces.push_listeners.append(self._shown)
            self._surfaces.close_listeners.append(self._note_change)
            if hasattr(self._surfaces, "page_listeners"):
                self._surfaces.page_listeners.append(self._page_approved)
            self._listening = True

    async def _page_approved(self, approval: str, surface_id: str, title: str) -> None:
        """Replace the exact prompt, even before the running reply's first save."""
        page = {"type": "surface", "surface_id": surface_id, "title": title, "kind": "page"}

        def matches(part: dict) -> bool:
            return part.get("type") == "surface" and part.get("surface_id") == approval

        for turn in self._turns.values():
            if any(matches(part) for part in turn.parts):
                async with turn.saving:
                    # A final save may be queued behind us, or may just have committed.
                    turn.parts = [page if matches(p) else p for p in turn.parts]
                    if not turn.finished:
                        self._note_change()
                        await self._save_locked(turn, "running")
                        return
                break

        # Keep the original timestamp so an idle session stays idle.
        async with self._db.session() as s:
            row = await s.scalar(
                select(ChatMessage)
                .where(
                    self._mine,
                    ChatMessage.role == "assistant",
                    ChatMessage.status != "deleted",
                    ChatMessage.parts.contains([{"type": "surface", "surface_id": approval}]),
                )
                .order_by(ChatMessage.id.desc())
                .limit(1)
                .with_for_update()
            )
            if row is None:
                return
            row.parts = [page if matches(p) else p for p in row.parts]
            await s.commit()
        self._page_revision += 1
        self._note_change()

    def _shown(self, session_id: str | None, surface_id: str, title: str, kind: str) -> None:
        """A card or app was pushed: it belongs to the reply its session is making (a session makes one at a time)."""
        turn = next(
            (
                t
                for t in self._turns.values()
                if t.session_id == session_id and t.activity != "waiting" and not t.finished
            ),
            None,
        )
        if turn is not None and all(p.get("surface_id") != surface_id for p in turn.parts):
            turn.parts.append({"type": "surface", "surface_id": surface_id, "title": title, "kind": kind})
            self._note_change()

    def stop(self, message_id: int) -> bool:
        """End a reply the app asked for; one that is not running needs nothing. False for one that is being written
        in Telegram: it ends with the bot's own request."""
        turn = self._turns.get(message_id)
        if turn is None:
            return True
        if turn.origin == "telegram":
            return False
        turn.stopped = self._cut(turn) or turn.stopped
        return True

    async def page_answer(self, reply_id: int) -> dict | None:
        """Read one finished answer. Never return the live stream or the rest of the conversation."""
        asked = aliased(ChatMessage)
        async with self._db.session() as s:
            source = await s.scalar(
                select(asked.parts)
                .join(ChatMessage, ChatMessage.reply_to == asked.id)
                .where(
                    self._mine, ChatMessage.id == reply_id, ChatMessage.role == "assistant",
                    asked.agent_id == self._settings.agent_id, asked.role == "user", asked.status != "deleted",
                )
            )
        if not source or not (page := source[0].get("page")):
            return None
        deadline = time.monotonic() + WAIT_SECONDS
        while reply_id in self._turns:
            try:
                await asyncio.wait_for(self._changed.wait(), deadline - time.monotonic())
            except TimeoutError:
                return {"status": "running"}
        async with self._db.session() as s:
            reply = await s.scalar(select(ChatMessage).where(self._mine, ChatMessage.id == reply_id))
        if not reply or reply.status == "deleted":
            return None
        status = reply.status if reply.status in ("done", "failed", "stopped") else "interrupted"
        logger.info("page question card=%s reply=%s result=%s", page["surface"], reply_id, status)
        if status != "done":
            return {"status": status}
        parts = _visible(reply.parts)
        text = "\n\n".join(p["text"] for p in parts if p["type"] == "text")
        more = len(text) > 12000 or any(p["type"] != "text" for p in parts)
        return {"status": "done", "text": text[:12000], "more": more}

    async def spoken_parts(self, reply_id: int, index: int | None) -> tuple[list[str], bool]:
        """Use the same in-memory turn as messages. Wait without holding a database session."""
        if type(reply_id) is not int or not 0 < reply_id <= ID_MAX:
            return [], False
        deadline = time.monotonic() + WAIT_SECONDS
        while turn := self._turns.get(reply_id):
            words = _voice_pieces(turn.parts, turn)
            if index is None or index < len(words):
                return words, True
            try:
                await asyncio.wait_for(self._changed.wait(), deadline - time.monotonic())
            except TimeoutError:
                return words, True

        async with self._db.session() as s:
            row = await s.scalar(
                select(ChatMessage).where(
                    self._mine,
                    ChatMessage.id == reply_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status.in_(("done", "stopped", "interrupted", "failed")),
                )
            )
            return (_voice_pieces(row.parts, None) if row else []), False

    async def device_denied(self, device: Any) -> None:
        """A phone's chat permission was taken back, or it was revoked: its waiting reads end now (each checks again
        and is refused) and the replies it started, running or waiting, end as ``interrupted``: ``stopped`` is only for
        the owner's Stop. What a reply did before it ended stays done."""
        self.voice.denied(device.id)
        for turn in list(self._turns.values()):
            if turn.device_id == device.id:
                self._cut(turn)
        self._changed.set()  # not _note_change: nothing changed for the other readers, so their rev stays
        self._changed = asyncio.Event()

    async def start_new(self, origin: str, client_id: str | None = None) -> None:
        """The next message starts a new session. The one so far ends once its turns are done. A repeated
        ``client_id`` changes nothing."""
        async with self._accept:
            try:
                async with self._db.session() as s:
                    if await self._known(s, client_id, "new") is not None:
                        return
                    last = await s.execute(
                        select(ChatMessage.role)
                        .where(self._mine, ChatMessage.status != "deleted", ChatMessage.origin != "background")
                        .order_by(ChatMessage.id.desc())
                        .limit(1)
                    )
                    row = ChatMessage(agent_id=self._settings.agent_id, role="new", origin=origin, client_key=client_id)
                    if last.scalar() in (None, "new"):
                        if client_id is None:
                            return
                        # Nothing to divide, so no page shows this row. It only keeps the client_id: without it a
                        # repeat would cut off what came in between.
                        row.status = "deleted"
                    session_id = await self._current_session(s)
                    s.add(row)
                    await s.commit()
            except BadId:
                raise
            except Exception as exc:
                logger.warning("a new chat could not be started (%s)", type(exc).__name__)
                raise NotSaved from None
        self._note_change()
        if session_id is not None:
            self._track(self._end(session_id), "owner-chat-end")

    async def close(self) -> None:
        """End the app's turns and wait until every reply is saved, while the database is still there."""
        for turn in self._turns.values():
            if turn.origin != "telegram":
                self._cut(turn)
        for task in self._closing:
            task.cancel()
        await self.voice.close()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(CLOSE_SECONDS):
                while self._turns or self._closing:
                    await asyncio.sleep(0.05)

    @staticmethod
    def _cut(turn: Turn) -> bool:
        """Cancel the turn, once, and not when it is ending already: that would cut off its last save. A task
        cancelled before its first step would run none of its code, not even the end of the reply, so it ends itself."""
        if turn.finished or turn.cut:
            return False
        turn.cut = True
        return turn.task.cancel() if turn.begun else True

    async def _end(self, session_id: str) -> None:
        # end_conversation looks back on the conversation before it waits for the session lock.
        while any(turn.session_id == session_id for turn in self._turns.values()):
            await self._changed.wait()
        try:
            await self._runner.end_conversation(session_id)
        except Exception as exc:
            logger.warning("a session of the owner's chat did not end cleanly (%s)", type(exc).__name__)

    async def sweep(self) -> int:
        """Delete this agent's messages past their year, hidden (`deleted`) ones too, whatever the switch says. The
        number of rows. No lock: an insert never touches a row this old, and a page read that misses one is harmless."""
        before = datetime.now(UTC) - timedelta(days=KEEP_DAYS)
        try:
            await self.files.sweep(before)
        except Exception as exc:
            logger.warning("Could not sweep chat files (%s)", type(exc).__name__)
        await asyncio.to_thread(chat_screens.sweep, self._screens)
        try:
            await asyncio.to_thread(self.previews.sweep, before.timestamp())
        except OSError:
            logger.warning("Could not sweep media previews")
        async with self._db.session() as s:
            await s.execute(
                delete(OwnerUpdate).where(
                    OwnerUpdate.agent_id == self._settings.agent_id, OwnerUpdate.created_at < before
                )
            )
            result = await s.execute(
                delete(ChatMessage).where(self._mine, ChatMessage.created_at < before, ChatMessage.status != "running")
            )
            await s.commit()
        return result.rowcount

    # ---- reading ---------------------------------------------------------------------------------------------------

    @property
    def _rev(self) -> str:
        rev = f"{self._epoch}-{self._count}"
        return f"{rev}:{self._page_revision}" if self._page_revision else rev

    def _note_change(self) -> None:
        self._count += 1
        self._changed.set()
        self._changed = asyncio.Event()

    def updates_changed(self) -> None:
        self._updates_count += 1
        self._note_change()

    async def unread(self, s: AsyncSession) -> int:
        return await s.scalar(
            select(func.count())
            .select_from(OwnerUpdate)
            .where(OwnerUpdate.agent_id == self._settings.agent_id, OwnerUpdate.read_at.is_(None))
        )

    async def page(
        self,
        *,
        before: int | None = None,
        after: int | None = None,
        session: str | None = None,
        seen: str | None = None,
        limit: int = 50,
        tables: bool = False,
        charts: bool = False,
        files: bool = False,
        views: bool = False,
        updates: bool = False,
        cards: bool = False,
        media: bool = False,
        next_steps: bool = False,
        pages: bool = False,
        recheck: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Messages in order: the newest, those ``before`` an id, or those ``after`` one. With ``after`` and the last
        ``rev`` as ``seen``, the answer waits for a change; without ``seen`` it never waits. A ``seen`` of an earlier
        run never matches, so the read returns at once. IDs survive a restart. ``reset`` supplies a fresh page
        when an approved page has replaced a card in an earlier reply. ``open_surfaces`` names every card
        and app that is open now, so a client learns that one was closed without reading its message again. ``recheck``
        is awaited after any waiting and before the read: a phone whose permission was taken back meanwhile gets
        ``Refused`` from it and no messages."""
        self.listen()
        if session is None and after is not None and seen is not None:
            if seen == self._rev:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._changed.wait(), WAIT_SECONDS)
                if recheck is not None:
                    await recheck()
            if self._turns:
                # Also when something had changed already: while a reply is written, something always has.
                chars = sum(len(p["text"]) for t in self._turns.values() for p in t.parts if p["type"] == "text")
                await asyncio.sleep(
                    GATHER_SECONDS + (GATHER_MAX_SECONDS - GATHER_SECONDS) * min(chars / GATHER_MAX_CHARS, 1)
                )
                if recheck is not None:
                    await recheck()
        query = select(ChatMessage).where(self._mine, ChatMessage.status != "deleted").limit(limit + 1)
        if session is not None:
            query = query.where(ChatMessage.session_id == session)
        if not updates:
            query = query.where(ChatMessage.role != "result")
        async with self._accept:
            # A completed reply can be behind the cursor of a waiting client.
            reset = bool(
                session is None
                and after is not None
                and seen
                and self._page_revision
                and not seen.endswith(f":{self._page_revision}")
            )
            if reset:
                after = None
            if after is not None:
                query = query.where(ChatMessage.id > after).order_by(ChatMessage.id)
            else:
                query = query.order_by(ChatMessage.id.desc())
                if before is not None:
                    query = query.where(ChatMessage.id < before)
            updates_rev = f"{self._epoch}-{self._updates_count}"
            rev, running = self._rev, dict(self._turns)  # before the read: what changes during it is the next answer
            async with self._db.session() as s:
                start = await chat_history.start(s, self._settings.agent_id)
                unread = await self.unread(s) if updates else None
                rows = list((await s.execute(query)).scalars())
                # A running reply is read from memory: a card it has just made is not in its row yet.
                parts = {row.id: list(running[row.id].parts if row.id in running else row.parts) for row in rows}
                questions = [p for shown in parts.values() for p in shown if p["type"] == "card"]
                answers = {}
                if cards and questions:
                    keys = ["card:" + p["id"] for p in questions]
                    answered = await s.execute(
                        select(ChatMessage.client_key, ChatMessage.parts).where(
                            self._mine, ChatMessage.role == "user", ChatMessage.client_key.in_(keys)
                        )
                    )
                    answers = {key: items[0]["answer"] for key, items in answered if items and items[0].get("answer")}
                surfaces = {p["surface_id"] for shown in parts.values() for p in shown if p["type"] == "surface"}
                found = await s.execute(
                    select(A2uiSurface.surface_id, A2uiSurface.status).where(
                        A2uiSurface.agent_id == self._settings.agent_id,
                        or_(A2uiSurface.status == "live", A2uiSurface.surface_id.in_(surfaces)),
                    )
                )
                states = {surface_id: status for surface_id, status in found}
                live_voice = any(row.id in running for row in rows) and await self.voice.live_available(s)
        more = len(rows) > limit
        rows = rows[:limit] if after is not None else rows[:limit][::-1]
        return {
            "rev": rev,
            "start": start,
            **({"unread": unread, "updates_rev": updates_rev} if updates else {}),
            "reset": reset,
            "more": more,
            "open_surfaces": sorted(surface_id for surface_id, status in states.items() if status == "live"),
            "messages": [
                _message(
                    row,
                    running.get(row.id),
                    parts[row.id],
                    states,
                    tables,
                    charts,
                    files,
                    views,
                    updates,
                    answers if cards else None,
                    media,
                    next_steps,
                    live_voice,
                    pages,
                )
                for row in rows
            ],
        }

    @property
    def _screens(self) -> Path:
        return self.files.root / "screens"

    async def view(self, run_id: str, n: str) -> Response:
        """One picture of a run that a step of this chat names."""
        if not _RUN.fullmatch(run_id) or not _VIEW.fullmatch(n):
            return Response(status_code=404)
        found = [turn.steps.snapshot() for turn in self._turns.values()]
        # shortcut: reads a year of one owner's replies without an index, add one when this takes long
        query = select(ChatMessage.steps).where(self._mine, cast(ChatMessage.steps, String).contains(run_id))
        async with self._db.session() as s:
            found += await s.scalars(query)
        kept = [
            v["count"]
            for steps in found
            if steps
            for step in steps["items"]
            for v in step.get("views", ())
            if v["run"] == run_id
        ]
        if int(n) > max(kept, default=0):
            return Response(status_code=404)
        runs = self._screens if run_id.startswith("screen-") else Path(self._settings.workspace_dir) / "browser-task"
        path = runs / run_id / f"view-{int(n):03d}.jpg"
        try:
            info = await asyncio.to_thread(path.lstat)
        except (FileNotFoundError, NotADirectoryError):
            return Response(status_code=410)  # `prune_runs` or `chat_screens.sweep` has deleted the run
        if not stat.S_ISREG(info.st_mode):
            return Response(status_code=404)
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Cache-Control": "private, max-age=86400, immutable",
        }
        return FileResponse(path, stat_result=info, headers=headers, media_type="image/jpeg")


def _surface(part: dict[str, Any], status: str | None) -> dict[str, Any]:
    """A surface part with the state it has now. Only "resolved" is told apart: "expired" has several causes (expiry,
    the limit on live apps, a withdrawn card, a restart), and a card that is gone was deleted after its retention."""
    if status == "live":
        return {**part, "state": "open"}
    message = "This was answered or closed." if status == "resolved" else "This is no longer available."
    return {**part, "state": "closed", "message": message}


def _visible(parts: list[dict]) -> list[dict]:
    return [part for part in parts if not part.get("hidden")]


def _shown_part(
    role: str,
    part: dict[str, Any],
    states: dict[str, str],
    tables: bool,
    charts: bool,
    files: bool,
    answers: dict[str, str] | None = None,
    media: bool = False,
    pages: bool = False,
) -> dict[str, Any]:
    if part["type"] == "web_media" and not media:
        return {"type": "text", "text": chat_media.lines(part)}
    if part["type"] == "card":
        if answers is None:
            return {"type": "text", "text": chat_card.lines(part)}
        label = answers.get("card:" + part["id"])
        if label:
            return {**part, "state": "answered", "answer": label}
        return {**part, "state": "closed" if chat_card.expired(part) else "open"}
    if role == "user" and "suggested" in part:
        mark = {"page": part["page"]} if pages and "page" in part else {}
        return {"type": "text", "text": part["text"], **mark}
    if role == "user" and "answer" in part:
        return {"type": "text", "text": part["text"], **({"answer": part["answer"]} if answers is not None else {})}
    if part["type"] in ("file", "image", "video") and not files:
        if role == "user" and part["type"] == "image":
            return {"type": "text", "text": "Picture"}
        label = {"image": "Picture", "video": "Video", "file": "File"}[part["type"]]
        return {"type": "text", "text": f"{label}: {' '.join(part['name'].splitlines())}"}
    if part["type"] == "chart" and not charts:
        part = {"type": "text", "text": chat_chart.table(part["chart"])}
    if part["type"] == "surface":
        return _surface(part, states.get(part["surface_id"]))
    if part["type"] == "text" and role == "assistant":
        text = _clean(part["text"])
        return {"type": "text", "text": text if tables else tables_to_lists(text)}
    return part


def _voice_pieces(parts: list[dict], turn: Turn | None) -> list[str]:
    return pieces(_voice_parts(parts, turn), growing=turn is not None)


def _voice_parts(parts: list[dict], turn: Turn | None) -> list[dict]:
    shown = [
        _shown_part("assistant", part, {}, tables=True, charts=True, files=True, answers={}, media=True)
        for part in _visible(parts)
    ]
    if turn and turn.new_paragraph and shown and shown[-1]["type"] == "text":
        # write() inserts this boundary before any more text after a tool.
        shown[-1]["text"] += "\n\n"
    return shown


def _message(
    row: ChatMessage,
    turn: Turn | None,
    parts: list[dict[str, Any]],
    states: dict[str, str],
    tables: bool,
    charts: bool,
    files: bool,
    views: bool,
    updates: bool = False,
    answers: dict[str, str] | None = None,
    media: bool = False,
    next_steps: bool = False,
    live_voice: bool = False,
    pages: bool = False,
) -> dict[str, Any]:
    status, activity = row.status, None
    steps = turn.steps.snapshot() if turn else row.steps
    if turn is None and status in ("running", "interrupted"):  # ChatTranscript.settle leaves the steps as they were
        status = "interrupted"
        steps = interrupted(steps)
    elif status == "running":
        activity = {"state": turn.activity, **({"tool": turn.tool} if turn.activity == "tool" else {})}
    if steps:
        steps = with_failures(steps)
    if steps and not views:
        steps = {**steps, "items": [{k: v for k, v in item.items() if k != "views"} for item in steps["items"]]}
    shown = [
        _shown_part(row.role, part, states, tables, charts, files, answers, media, pages) for part in _visible(parts)
    ]
    if not updates:
        shown = [part for part in shown if part["type"] != "about"]
    if row.role == "user" and not files and len(shown) > 1 and not any(p["type"] == "about" for p in shown):
        shown = _text("\n".join(part["text"] for part in shown))
    return {
        "id": row.id,
        "role": row.role,
        "origin": row.origin,
        "status": status,
        "reply_to": row.reply_to,
        "session": row.session_id,
        "at": row.created_at.isoformat(),
        "activity": activity,
        "steps": steps,
        "client_id": row.client_key if row.role in ("user", "new") else None,
        "parts": shown,
        **(
            {"voice_ready": True}
            if live_voice and turn and status == "running" and ready(_voice_parts(parts, turn))
            else {}
        ),
        **({"next": _steps_of(row.parts) if status == "done" else []} if next_steps else {}),
    }


def _steps_of(parts: list[dict[str, Any]]) -> list[str]:
    """The next steps a finished reply offers."""
    return next((part["next"] for part in parts if "next" in part), [])


# ---- routes --------------------------------------------------------------------------------------------------------


def _update_parts(body: str) -> list[dict[str, Any]]:
    """A report is text. Only a complete chart fence with valid chat data becomes a chart."""
    parts = []
    start = 0
    for match in re.finditer(r"^```chart[ \t]*\r?\n(.*?)^```[ \t]*\r?$", body, re.MULTILINE | re.DOTALL):
        try:
            chart = chat_chart.normalize(json.loads(match[1]))
        except (ValueError, TypeError, OverflowError, RecursionError):
            continue
        if match.start() > start:
            parts.extend(_text(body[start : match.start()]))
        parts.append(chat_chart.part(chart))
        start = match.end()
    return parts + _text(body[start:]) if start < len(body) else parts


_UPDATE_GROUPS = {"Check": "checks", "Goal": "goals"}


def _update_item(row: OwnerUpdate) -> dict[str, Any]:
    return {
        "id": row.id,
        "kind": row.kind,
        "source": row.source,
        "group": _UPDATE_GROUPS.get(row.source, "tasks"),
        "needs_look": row.kind == "warning",
        "title": row.title,
        "preview": plain(row.body)[:200],
        "created_at": row.created_at.isoformat(),
        "read_at": row.read_at.isoformat() if row.read_at else None,
    }


def _refuse(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _number(request: Request, name: str) -> int | None:
    value = request.query_params.get(name)
    if value is None:
        return None
    if abs(number := int(value)) > ID_MAX:
        raise ValueError(name)
    return number


async def _body(request: Request) -> dict[str, Any]:
    """The JSON object that was sent, empty when there is none."""
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        body = None
    return body if isinstance(body, dict) else {}


def page_words(value: Any) -> str:
    text = value.strip(" \n") if isinstance(value, str) else ""
    if (
        not text or text != value or text.startswith("/") or text.count("\n") >= 10
        or any(c not in "\n\u200d" and unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp", "Co", "Cs"} for c in text)
        or len(text.encode("utf-16-le")) > 1000
    ):
        raise CardError(422, "INVALID_QUESTION", "Check the page question.")
    return text


def _client_id(body: dict[str, Any]) -> str | None:
    client_id = body.get("client_id")
    if client_id is not None and (not isinstance(client_id, str) or not 0 < len(client_id) <= 64):
        raise BadId("client_id must be a text of up to 64 characters.")
    if client_id is not None and client_id.startswith(("result:", "card:", "next:", FILES_KEY)):
        raise BadId("This client_id is reserved.")
    if client_id is not None and _clean(client_id) != client_id:
        raise BadId("client_id has a character that cannot be stored.")
    return client_id


def _phone(request: Request) -> Any:
    """The device id of a call made with a phone's token, else None (the owner's or the proxy's secret)."""
    caller: Caller | None = getattr(request.state, "caller", None)
    return caller.device.id if caller is not None and caller.proof == "device" and caller.device is not None else None


def build_owner_chat_routes(chat: OwnerChat, guard: OwnerGuard, autonomy: Any = None) -> list[Route]:
    def origin(request: Request) -> str:
        return "phone" if _phone(request) is not None else "companion"

    async def recheck(request: Request, path: str) -> None:
        """After a wait: ``Refused`` when a phone no longer holds ``chat``. The owner's and the proxy's calls pass."""
        if _phone(request) is None:
            return
        caller = await guard.resolve(request, CHAT)
        if not caller.granted:
            raise Refused(guard.chat_refusal(request, caller, path), caller.refusal != DEVICE_TOKEN_UNCHECKED)

    def while_on(handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
        async def checked(request: Request) -> Response:
            if not chat.enabled:
                return _refuse(404, "CHAT_OFF", "Chat in the companion app is switched off.")
            try:
                return await handler(request)
            except Refused as refused:
                return refused.answer
            except NotSaved:
                return _refuse(503, "NOT_SAVED", "Nous could not save this. Try again.")
            except (chat_files.UploadError, CardError) as exc:
                return _refuse(exc.status, exc.code, str(exc))
            except BadId as exc:
                return _refuse(400, "BAD_REQUEST", str(exc))

        return checked

    def valid_id(value: Any) -> bool:
        return type(value) is int and 0 < value <= ID_MAX

    async def updates(request: Request) -> JSONResponse:
        try:
            before, limit = _number(request, "before"), _number(request, "limit")
        except ValueError:
            raise BadId("before and limit must be whole numbers.") from None
        limit = 30 if limit is None else min(max(limit, 1), PAGE_MAX)
        query = select(OwnerUpdate).where(OwnerUpdate.agent_id == chat._settings.agent_id)
        group = request.query_params.get("group")
        if group is not None:
            if group != "tasks" and group not in _UPDATE_GROUPS.values():
                raise BadId("Choose checks, tasks or goals.")
            query = query.where(case(_UPDATE_GROUPS, value=OwnerUpdate.source, else_="tasks") == group)
        if before is not None:
            query = query.where(OwnerUpdate.id < before)
        async with chat._db.session() as s:
            rows = (await s.scalars(query.order_by(OwnerUpdate.id.desc()).limit(limit + 1))).all()
            return JSONResponse(
                {
                    "updates": [_update_item(row) for row in rows[:limit]],
                    "more": len(rows) > limit,
                    "unread": await chat.unread(s),
                }
            )

    async def detail(request: Request) -> JSONResponse:
        try:
            key = int(request.path_params["id"])
        except ValueError:
            key = 0
        if valid_id(key):
            async with chat._db.session() as s:
                row = await s.scalar(
                    select(OwnerUpdate).where(OwnerUpdate.agent_id == chat._settings.agent_id, OwnerUpdate.id == key)
                )
                if row is not None:
                    kept = await s.scalars(
                        select(ChatMessage.parts)
                        .where(chat._mine, ChatMessage.client_key.in_(file_keys(row.source_key)))
                        .order_by(ChatMessage.id)
                    )
                    files = request.query_params.get("files") == "1"
                    parts = [_shown_part("assistant", part, {}, True, True, files) for held in kept for part in held]
                    return JSONResponse(
                        {**_update_item(row), "body": row.body, "parts": _update_parts(row.body) + parts}
                    )
        return _refuse(404, "NOT_FOUND", "This update is unavailable.")

    async def mark_read(request: Request) -> JSONResponse:
        body = await _body(request)
        await recheck(request, "/updates/read")
        ids = body.get("ids")
        if body.keys() == {"ids"} and isinstance(ids, list) and 0 < len(ids) <= PAGE_MAX and all(map(valid_id, ids)):
            which = OwnerUpdate.id.in_(ids)
        elif body.keys() == {"up_to"} and valid_id(body["up_to"]):
            which = OwnerUpdate.id <= body["up_to"]
        else:
            raise BadId("Give up to 100 ids or one up_to id.")
        async with chat._db.session() as s:
            changed = await s.execute(
                update(OwnerUpdate)
                .where(OwnerUpdate.agent_id == chat._settings.agent_id, OwnerUpdate.read_at.is_(None), which)
                .values(read_at=datetime.now(UTC))
            )
            await s.commit()
            if changed.rowcount:
                chat.updates_changed()
            return JSONResponse({"unread": await chat.unread(s)})

    async def upload(request: Request) -> JSONResponse:
        if not chat._settings.attachments_enabled:
            return _refuse(404, "ATTACHMENTS_OFF", "Attachments are switched off.")
        name = request.headers.get("x-nous-filename")
        if not name or not request.headers.get("content-type"):
            return _refuse(400, "BAD_REQUEST", "Include X-Nous-Filename and Content-Type.")
        try:
            data = await chat_files.read_upload(request)
        finally:
            await recheck(request, "/conversation/files")
        try:
            saved = await chat.files.upload(unquote(name), data, request.headers.get("x-nous-draft-files", ""))
        except chat_files.UploadError:
            raise
        except Exception as exc:
            logger.warning("Could not save a chat upload (%s)", type(exc).__name__)
            raise NotSaved from None
        return JSONResponse(saved, status_code=201)

    async def file(request: Request) -> Response:
        return await chat.files.serve(
            request.path_params["id"],
            request.query_params.get("download") == "1",
            preview=request.query_params.get("preview") == "1",
        )

    async def picture_preview(request: Request) -> Response:
        return await chat.previews.read_picture("picture-" + request.path_params["key"])

    async def view(request: Request) -> Response:
        return await chat.view(request.path_params["run_id"], request.path_params["n"])

    def reading(handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
        async def checked(request: Request) -> Response:
            try:
                return await handler(request)
            except (Refused, BadId):
                raise
            except Exception as exc:
                logger.warning("the owner's chat could not be read (%s)", type(exc).__name__)
                return _refuse(503, "NOT_READ", "Nous could not read the chat. Try again.")

        return while_on(checked)

    def zone_of(request: Request) -> ZoneInfo:
        try:
            return ZoneInfo(request.query_params.get("tz", ""))
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise BadId("Choose a valid time zone.") from None

    def day(value: str) -> date:
        try:
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                return date.fromisoformat(value)
        except ValueError:
            pass
        raise BadId("Use a valid date in YYYY-MM-DD format.")

    async def earlier(request: Request) -> JSONResponse:
        zone = zone_of(request)
        params = request.query_params
        first = day(params["from"]) if "from" in params else None
        last = day(params["to"]) if "to" in params else None
        if first and last and first > last:
            raise BadId("The first day must not be after the last day.")
        try:
            before, limit = _number(request, "before"), _number(request, "limit")
        except ValueError:
            raise BadId("before and limit must be whole numbers.") from None
        limit = 30 if limit is None else min(max(limit, 1), PAGE_MAX)
        async with chat._db.session() as s:
            return JSONResponse(
                await chat_history.earlier(s, chat._settings.agent_id, zone, first, last, before, limit)
            )

    async def search(request: Request) -> JSONResponse:
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 4096:
                return _refuse(413, "TOO_LONG", "Search requests can be up to 4 KiB.")
            raw.extend(chunk)
        try:
            body = json.loads(raw.decode())
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("q"), str):
            raise BadId("Supply a search term.")
        q = chat_search.normalize(body["q"])
        before, limit = body.get("before"), body.get("limit", 20)
        if (
            body.keys() - {"q", "before", "limit"}
            or not 1 <= len(q) <= 120 or _clean(q) != q
            or ("before" in body and not valid_id(before))
            or type(limit) is not int or not 1 <= limit <= 20
        ):
            raise BadId("Use 1–120 characters, a positive message ID and a limit of 1–20.")
        async with chat_search.gate:
            await recheck(request, "/conversation/search")
            if not chat.enabled:
                return _refuse(404, "CHAT_OFF", "Chat in the companion app is switched off.")
            async with chat._db.session() as s:
                page = await chat_search.search(s, chat._settings.agent_id, q, before, limit)
            await recheck(request, "/conversation/search")
            if not chat.enabled:
                return _refuse(404, "CHAT_OFF", "Chat in the companion app is switched off.")
            return JSONResponse(page, headers={"Cache-Control": "private, no-store"})

    async def days(request: Request) -> JSONResponse:
        zone = zone_of(request)
        try:
            first = day(request.query_params.get("month", "") + "-01")
        except BadId:
            raise BadId("Use a valid month in YYYY-MM format.") from None
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
        async with chat._db.session() as s:
            return JSONResponse({"days": await chat_history.days(s, chat._settings.agent_id, zone, first, last)})

    async def read(request: Request) -> JSONResponse:
        """GET /conversation/messages"""
        try:
            before, after = _number(request, "before"), _number(request, "after")
            limit = _number(request, "limit")
        except ValueError:
            return _refuse(400, "BAD_REQUEST", "before, after and limit must be whole numbers.")
        limit = 50 if limit is None else min(max(limit, 1), PAGE_MAX)

        page = await chat.page(
            before=before,
            after=after,
            session=request.query_params.get("session"),
            seen=request.query_params.get("seen"),
            limit=limit,
            tables=request.query_params.get("tables") == "1",
            charts=request.query_params.get("charts") == "1",
            files=request.query_params.get("files") == "1",
            views=request.query_params.get("views") == "1",
            updates=request.query_params.get("updates") == "1",
            cards=request.query_params.get("cards") == "1",
            media=request.query_params.get("media") == "1",
            next_steps=request.query_params.get("next") == "1",
            pages=request.query_params.get("pages") == "1",
            recheck=lambda: recheck(request, "/conversation/messages"),
        )
        return JSONResponse(page)

    async def send(request: Request) -> JSONResponse:
        """POST /conversation/messages"""
        body = await _body(request)
        await recheck(request, "/conversation/messages")  # the body can arrive long after the check of the call
        if "page" in body:
            page = body["page"]
            key = _client_id(body)
            if (not key or not isinstance(page, dict) or body.keys() != {"page", "client_id"}
                    or page.keys() != {"surface", "version", "text"}):
                raise BadId("Send only the page question and its client_id.")
            sid = page["surface"]
            if (not getattr(chat._settings, "a2ui_page_cards_enabled", False) or not isinstance(sid, str)
                    or not sid or _clean(sid) != sid or not valid_id(page["version"])):
                return _refuse(404, "PAGE_UNAVAILABLE", "This page is unavailable.")
            words = page_words(page["text"])
            part = {"type": "text", "text": words, "suggested": True, "page": {"surface": sid}}
            return await submit(request, words, f"next:page:{key}", answer=part, page_version=page["version"])
        if "card" in body:
            card = body["card"]
            if len(body) != 1 or not isinstance(card, dict) or not valid_id(card.get("message")):
                raise BadId("Send only the card answer with its message id.")
            key, answer = await chat.card_answer(card)
            return await submit(request, answer["text"], key, answer=answer)
        if "next" in body:
            step = body["next"]
            if len(body) != 1 or not isinstance(step, dict) or not valid_id(step.get("message")):
                raise BadId("Send only the next step with its message id.")
            words = step.get("text")
            if not isinstance(words, str) or not 0 < len(words) <= STEP_MAX_CHARS:
                raise BadId("Send the words of the step.")
            # The server makes the key, so the database lets one press through for each reply.
            part = {"type": "text", "text": words, "suggested": True}
            return await submit(request, words, f"next:{step['message']}", answer=part, step_of=step["message"])
        files = chat_files.upload_ids(body, chat._settings)
        text = body.get("text", "")
        if not isinstance(text, str) or not (text.strip() or files):
            return _refuse(400, "BAD_REQUEST", "Write a message first.")
        update_id = body.get("update")
        if "update" in body and (not valid_id(update_id) or text.strip().lower() == "/new"):
            raise BadId("Ask a question about an update using its id.")
        client_id = _client_id(body)
        if len(text) > TEXT_MAX_CHARS:
            return _refuse(413, "TOO_LONG", f"This message is too long. The limit is {TEXT_MAX_CHARS:,} characters.")
        if text.strip().lower() == "/new":
            if files:
                raise BadId("Send the files separately from /new.")
            await chat.start_new(origin(request), client_id)
            return JSONResponse({"new": True}, status_code=202)
        if _BOT_COMMAND.match(text.strip()):
            return _refuse(422, "TELEGRAM_ONLY", "This command works in Telegram only.")
        options = {}
        if files:
            options["files"] = files
        if update_id:
            options["update_id"] = update_id
        return await submit(request, text.strip(), client_id, **options)

    async def submit(request: Request, text: str, client_id: str | None, **options: Any) -> JSONResponse:
        try:
            reply = await chat.send(
                text,
                client_id,
                **options,
                origin=origin(request),
                device_id=_phone(request),
                recheck=lambda: recheck(request, "/conversation/messages"),
            )
            if "page_version" in options:
                logger.info(
                    "page question card=%s reply=%s result=accepted", options["answer"]["page"]["surface"], reply
                )
            return JSONResponse({"id": reply}, status_code=202)
        except Refused as refused:
            # The permission may have been taken back after the check and before the reply was there to be ended. A
            # phone that cannot be looked up now is refused too (503), but its other replies go on. The message stays:
            # a repeat gets the same reply's id.
            if refused.denied:
                await chat.device_denied(request.state.caller.device)
            raise
        except Busy:
            return _refuse(429, "BUSY", "Nous is still answering your last messages. Try again in a moment.")

    async def page_answer(request: Request) -> JSONResponse:
        key = request.path_params["id"]
        missing = _refuse(404, "ANSWER_UNAVAILABLE", "This answer is unavailable.")
        if (not getattr(chat._settings, "a2ui_page_cards_enabled", False) or not key.isdecimal()
                or len(key) > 19 or not valid_id(int(key))):
            return missing
        answer = await chat.page_answer(int(key))
        await recheck(request, "/conversation/messages/{id}/page-answer")
        if not answer or not chat.enabled or not chat._settings.a2ui_page_cards_enabled:
            return missing
        return JSONResponse(answer, headers={"Cache-Control": "no-store"})

    async def stop(request: Request) -> JSONResponse:
        """POST /conversation/messages/{id}/stop"""
        message_id = request.path_params["id"]
        if message_id.isdecimal() and len(message_id) < 20 and not chat.stop(int(message_id)):
            return _refuse(
                409, "TELEGRAM_REPLY", "This reply is being written in Telegram, so it cannot be stopped here."
            )
        return JSONResponse({"ok": True})

    async def speak(request: Request) -> Response:
        async def allowed() -> None:
            if not chat.enabled:
                raise Refused(_refuse(404, "CHAT_OFF", "Chat in the companion app is switched off."), True)
            await recheck(request, "/conversation/voice")

        return await chat.voice.speak(request, allowed)

    async def voice_settings(request: Request) -> Response:
        settings = chat._settings
        if (
            not (settings.autonomy_settings_enabled and autonomy and autonomy.loaded)
            or settings.settings_overrides_ignored
        ):
            return _refuse(503, "VOICE_SETTINGS", "Nous could not load the voice settings.")
        return await chat.voice.settings(request)

    async def new(request: Request) -> JSONResponse:
        """POST /conversation/new"""
        body = await _body(request)
        await recheck(request, "/conversation/new")
        client_id = _client_id(body)
        # A marker written in the moment after the permission was taken back is accepted on purpose.
        await chat.start_new("telegram" if guard.proof(request) == "owner" else origin(request), client_id)
        return JSONResponse({"ok": True}, status_code=202)

    return [
        guard.chat_route("/companion/previews/picture-{key}", while_on(picture_preview), methods=["GET"]),
        guard.chat_route("/conversation/files", while_on(upload), methods=["POST"]),
        guard.chat_route("/conversation/files/{id}", while_on(file), methods=["GET"]),
        guard.chat_route("/conversation/views/{run_id}/{n}", while_on(view), methods=["GET"]),
        guard.chat_route("/updates", while_on(updates), methods=["GET"]),
        guard.chat_route("/updates/read", while_on(mark_read), methods=["POST"]),
        guard.chat_route("/updates/{id}", while_on(detail), methods=["GET"]),
        guard.chat_route("/conversation/voice", while_on(chat.voice.settings), methods=["GET"]),
        guard.chat_route("/conversation/voice", while_on(speak), methods=["POST"]),
        guard.chat_route("/conversation/voice/{reply_id:int}/pieces", while_on(chat.voice.words), methods=["GET"]),
        guard.route("/settings/read-aloud", while_on(voice_settings), methods=["PATCH"]),
        guard.chat_route("/conversation/earlier", reading(earlier), methods=["GET"]),
        guard.chat_route("/conversation/search", reading(search), methods=["POST"]),
        guard.chat_route("/conversation/days", reading(days), methods=["GET"]),
        guard.chat_route("/conversation/messages", reading(read), methods=["GET"]),
        guard.chat_route("/conversation/messages", while_on(send), methods=["POST"]),
        guard.chat_route("/conversation/messages/{id}/page-answer", reading(page_answer), methods=["GET"]),
        guard.chat_route("/conversation/messages/{id}/stop", while_on(stop), methods=["POST"]),
        guard.chat_route("/conversation/new", while_on(new), methods=["POST"]),
    ]
