"""Read the owner's conversations without joining, ending or marking any of them."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from nous.heart.owner_updates import title_of
from nous.storage.models import ChatMessage, Episode


async def start(s: AsyncSession, agent: str) -> int:
    """Turns are inserted in pairs in session order. Result links never divide a session."""
    messages = select(ChatMessage.id).where(
        ChatMessage.agent_id == agent, ChatMessage.status != "deleted", ChatMessage.role != "result",
        ChatMessage.origin != "background",
    )
    last = (
        await s.execute(messages.add_columns(ChatMessage.session_id).order_by(ChatMessage.id.desc()).limit(1))
    ).first()
    if last is None:
        return 0
    if last.session_id is None:  # visible New chat, with no turn after it
        return last.id
    # Walk back only through the current session on (agent_id, id), even on every long poll.
    previous = (
        messages.where(ChatMessage.session_id.is_distinct_from(last.session_id))
        .order_by(ChatMessage.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    return (
        await s.scalar(messages.where(ChatMessage.id > func.coalesce(previous, 0)).order_by(ChatMessage.id).limit(1))
        or 0
    )


def _sessions(agent: str, boundary: int, zone: ZoneInfo, first: date | None, last: date | None):
    # Filter on the first message *after* grouping. A range or a cursor must never split a conversation.
    sessions = (
        select(
            ChatMessage.session_id.label("session"),
            func.min(ChatMessage.id).label("first"),
            func.count().label("messages"),
        )
        .where(
            # The owner can account for almost all rows. A generic plan for an
            # average agent badly underestimates the number of messages to group.
            ChatMessage.agent_id == literal(agent, literal_execute=True),
            ChatMessage.id < boundary,
            ChatMessage.role.in_(("user", "assistant")),
            ChatMessage.status != "deleted",
            ChatMessage.session_id.is_not(None),
        )
        .group_by(ChatMessage.session_id)
        .subquery()
    )
    query = select(sessions, ChatMessage.created_at.label("at")).join(ChatMessage, ChatMessage.id == sessions.c.first)
    if first:
        query = query.where(ChatMessage.created_at >= datetime.combine(first, time.min, zone))
    if last and last < date.max:
        query = query.where(ChatMessage.created_at < datetime.combine(last + timedelta(days=1), time.min, zone))
    return query


async def days(s: AsyncSession, agent: str, zone: ZoneInfo, first: date, last: date) -> dict[str, int]:
    query = _sessions(agent, await start(s, agent), zone, first, last)
    rows = await s.execute(query)
    return Counter(row.at.astimezone(zone).date().isoformat() for row in rows)


async def earlier(
    s: AsyncSession, agent: str, zone: ZoneInfo, first: date | None, last: date | None, before: int | None, limit: int
) -> dict[str, Any]:
    query = _sessions(agent, await start(s, agent), zone, first, last).add_columns(
        ChatMessage.origin, ChatMessage.parts, ChatMessage.role
    )
    if before is not None:
        query = query.where(ChatMessage.id < before)
    rows = (await s.execute(query.order_by(ChatMessage.id.desc()).limit(limit + 1))).all()
    page = rows[:limit]
    titles = {}
    if page:
        episodes = await s.execute(
            select(Episode.session_id, Episode.title)
            .where(
                Episode.agent_id == agent, Episode.session_id.in_([r.session for r in page]), Episode.title.is_not(None)
            )
            .order_by(Episode.started_at)
        )
        titles = {key: " ".join(title.split()) for key, title in episodes if title.strip()}
    conversations = []
    for row in page:
        text = " ".join(p["text"] for p in row.parts if p["type"] == "text") if row.role == "user" else ""
        conversations.append(
            {
                "session": row.session,
                "first": row.first,
                "at": row.at.isoformat(),
                "messages": row.messages,
                "title": titles.get(row.session) or title_of(" ".join(text.split()), "Conversation"),
                "telegram": row.origin == "telegram",
            }
        )
    return {"conversations": conversations, "more": len(rows) > limit}
