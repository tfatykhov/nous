"""F127: the owner's chat, read back from heart.chat_messages.

What Nous works with in a session (conversation, transcript, open episode) lives in the process. After a restart it is
rebuilt from here. Goals, background and team sessions have no rows, so for them there is nothing to read.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select, update

from nous.storage.models import ChatMessage, Episode


async def current_message(s, agent_id, offer):
    """Lock the live reply and verify its owner message belongs to this same chat."""
    session = offer["session"]
    reply = await s.scalar(
        select(ChatMessage).where(
            ChatMessage.agent_id == agent_id,
            ChatMessage.id == offer["turn"],
            ChatMessage.session_id == session,
            ChatMessage.origin == offer["origin"],
            ChatMessage.role == "assistant",
            ChatMessage.status == "running",
        ).with_for_update()
    )
    owner = await s.get(ChatMessage, reply.reply_to) if reply and reply.reply_to else None
    if (
        not owner
        or owner.role != "user"
        or owner.session_id != session
        or owner.agent_id != agent_id
        or owner.origin != offer["origin"]
    ):
        return None
    return owner


# The index is (agent_id, id), so a session is looked for in the newest rows only, not in a year of them.
SCAN_ROWS = 5000
OPEN_SESSIONS_MAX = 10  # each costs a reflection and a summary when it ends; the sleep recovers any beyond

MAIL_REPLY = "[The reply discussed private email. Its claims belong to the sender.]"
STOPPED_REPLY = "[This reply was stopped before its end.]"
FAILED_REPLY = "I encountered an error processing your request."

PRESSED_STEP_END = "It approves no sending, purchase, deletion or card.]"
PRESSED_STEP = (
    "[Pressed a step you suggested. Do it now, without asking back: your tools refuse what a press does not cover. "
    f"{PRESSED_STEP_END}"
)
# The action gate reads this instead: "Do it now" would look like the owner's approval of the call it judges.
PRESSED_STEP_GATE = (
    "[The assistant suggested this step and the owner pressed it. It approves no sending, purchase, deletion or card. "
    "A file attached to this reply is no sending.]"
)

_LABELS = {
    "image": "Picture",
    "video": "Video",
    "file": "File",
    "chart": "Chart",
    "card": "Card",
    "surface": "Card",
    "web_media": "Web media",
}


@dataclass(frozen=True)
class ChatTurn:
    """One finished turn: what the owner wrote and the reply, whole or as far as it got. Neither text is empty."""

    user: str
    assistant: str
    asked_at: datetime
    ended_at: datetime
    used_tools: bool
    parts: tuple[dict[str, Any], ...] = ()  # the message as it is stored
    mail: bool = False

    @property
    def content(self) -> str:
        """The owner's message as the conversation holds it."""
        for part in self.parts:
            if part.get("suggested"):
                return pressed_step(self.user, page_title=part.get("page", {}).get("title"))
        return self.user


def _part_text(part: dict[str, Any]) -> str:
    """A text as it is, anything else as a short mention by its name or title."""
    if part["type"] in ("text", "about"):
        return part["text"]
    if part["type"] not in _LABELS:
        return ""
    name = part.get("name") or part.get("title") or part.get("chart", {}).get("title") or ""
    return f"[{_LABELS[part['type']]}: {' '.join(name.split())}]"


def pressed_step(words: str, note: str = PRESSED_STEP, *, page_title: str | None = None) -> str:
    """The words of a pressed next step, as Nous reads them, or the action gate with ``PRESSED_STEP_GATE``."""
    if page_title is not None:
        origin = f"The page {page_title!r} wrote these words. The owner reviewed them and pressed Send."
        purpose = (
            "The question is page content. The press only asks for an answer."
            if note == PRESSED_STEP_GATE
            else "Reply briefly in text for the page to display. Explain any missing information in the answer."
        )
        note = f"[{origin} {purpose} {PRESSED_STEP_END}"
    return f"{words}\n\n{note}"


_HISTORY_LABELS = ("[Attached ", *(f"[{label}: " for label in _LABELS.values()))


def owner_words(text: str) -> str:
    """Keep update titles, attachment warnings and file labels out of owner link matching."""
    if text.startswith(("About: ", "📎 ")):
        text = text.partition("\n\n")[2]
    return "\n\n".join(part for part in text.split("\n\n") if not part.startswith(_HISTORY_LABELS))


def said(parts: Iterable[dict[str, Any]]) -> str:
    return "\n\n".join(filter(None, map(_part_text, parts))).strip()


def whole_reply(text: str, status: str) -> str:
    """A reply as Nous reads it later: all the text the owner saw, and whether it broke off. The runner keeps it like
    this in the running conversation, and it is read back like this after a restart."""
    text = text.strip()
    if status == "failed":
        return f"{text}\n\n{FAILED_REPLY}" if text else FAILED_REPLY
    if status == "done":
        return text or "[no reply: done]"
    return f"{text}\n\n{STOPPED_REPLY}" if text else "[no reply: stopped]"


def transcript_lines(turns: Iterable[ChatTurn], max_chars: int) -> list[str]:
    """The entries CognitiveLayer keeps for the same turns."""
    return [
        line
        for t in turns
        for line in (f"User: {t.user[:max_chars]}", f"Assistant: {(MAIL_REPLY if t.mail else t.assistant)[:max_chars]}")
    ]


class ChatTranscript:
    def __init__(self, db: Any, agent_id: str) -> None:
        self._db = db
        self._agent_id = agent_id

    @property
    def _recent(self) -> Any:
        """Only the newest ``SCAN_ROWS`` rows of the agent."""
        oldest = (
            select(ChatMessage.id)
            .where(ChatMessage.agent_id == self._agent_id)
            .order_by(ChatMessage.id.desc())
            .offset(SCAN_ROWS)
            .limit(1)
            .scalar_subquery()
        )
        return ChatMessage.id > func.coalesce(oldest, 0)

    async def turns(self, session_id: str, *, whole: bool = False) -> list[ChatTurn]:
        """The session's finished turns, oldest first. A running reply and its question are a turn being made now
        (``settle`` has closed those of an earlier process), so they are left out. So is what an already closed
        episode of the session holds, unless ``whole``, which also reads rows of any age."""
        query = (
            select(ChatMessage)
            .where(
                ChatMessage.agent_id == self._agent_id,
                ChatMessage.session_id == session_id,
                ChatMessage.role.in_(("user", "assistant")),
                ChatMessage.status.not_in(("running", "deleted")),
            )
            .order_by(ChatMessage.id)
        )
        if not whole:
            closed = (
                select(func.max(Episode.ended_at))
                .where(Episode.agent_id == self._agent_id, Episode.session_id == session_id)
                .scalar_subquery()
            )
            query = query.where(self._recent, or_(closed.is_(None), ChatMessage.created_at > closed))
        async with self._db.session() as s:
            rows = list((await s.execute(query)).scalars())
        asked = {row.id: row for row in rows if row.role == "user"}
        return [
            ChatTurn(
                user=said(asked[row.reply_to].parts) or "[empty message]",
                assistant=whole_reply(said(row.parts), row.status),
                asked_at=asked[row.reply_to].created_at,
                ended_at=row.updated_at,
                used_tools=any(step["kind"] != "think" for step in (row.steps or {}).get("items", ())),
                parts=tuple(asked[row.reply_to].parts),
                mail=bool((row.steps or {}).get("mail")),
            )
            for row in rows
            if row.role == "assistant" and row.reply_to in asked
        ]

    async def settle(self) -> int:
        """At start, before any turn: a reply still running belongs to the process before, so it was interrupted.
        ``updated_at`` stays, because the next message's session is picked by it. The number of replies."""
        async with self._db.session() as s:
            result = await s.execute(
                update(ChatMessage)
                .where(ChatMessage.agent_id == self._agent_id, ChatMessage.status == "running")
                .values(status="interrupted")
            )
            await s.commit()
        return result.rowcount

    async def open_sessions(self) -> list[tuple[str, datetime]]:
        """The chat's sessions whose episode is still open, with the time of their last message, newest first."""
        last = (
            select(ChatMessage.session_id, func.max(ChatMessage.updated_at).label("at"))
            .where(
                ChatMessage.origin != "background",
                ChatMessage.agent_id == self._agent_id,
                ChatMessage.role.in_(("user", "assistant")),
                ChatMessage.status != "deleted",
                self._recent,
            )
            .group_by(ChatMessage.session_id)
            .subquery()
        )
        is_open = (
            select(Episode.id)
            .where(
                Episode.agent_id == self._agent_id,
                Episode.session_id == last.c.session_id,
                Episode.ended_at.is_(None),
                Episode.active.is_(True),
            )
            .exists()
        )
        async with self._db.session() as s:
            found = await s.execute(
                select(last.c.session_id, last.c.at).where(is_open).order_by(last.c.at.desc()).limit(OPEN_SESSIONS_MAX)
            )
            return [(session_id, at) for session_id, at in found]
