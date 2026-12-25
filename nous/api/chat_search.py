"""Read-only literal search in the owner's chat. Search terms never go to PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import Iterator, Sequence
from typing import Any

from sqlalchemy import Text, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nous.api import chat_history
from nous.storage.models import ChatMessage
from nous.tables_to_lists import _is_fence, _is_separator, table_cells

# Serialize searches without holding the live chat's lock or a connection while waiting.
gate = asyncio.Lock()
MAX_ROWS = 2_000
MAX_BYTES = 2 * 1024 * 1024
BATCH = 64


def normalize(text: str) -> str:
    return unicodedata.normalize("NFC", " ".join(text.split()))


_LINK = re.compile(r"!?\[([^\[\]]*)\]\(")
_PREFIX = re.compile(r"^\s*(?:>\s*)*(?:#{1,6}\s+|(?:[-*+]|\d+[.)])\s+)?")


def _labels(line: str) -> str:
    """Keep the label, skipping balanced parentheses in the destination too."""
    out = []
    start = 0
    while link := _LINK.search(line, start):
        out.extend((line[start : link.start()], link[1]))
        start = link.end()
        depth = 1
        while depth and start < len(line):
            char = line[start]
            start += 1
            if char == "\\":
                start += 1
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
    out.append(line[start:])
    return "".join(out)


_MARKS = re.compile(r'(https?://[^\s<>"`]+)|\*\*|__|~~|`+', re.IGNORECASE)


def _words(text: str) -> str:
    lines = text.split("\n")
    code = table = False
    separator = -1
    out = []
    for i, line in enumerate(lines):
        if i == separator:
            continue
        if _is_fence(line):
            code = not code
            table = False
            continue
        if not code:
            line = _labels(line)
            if "|" not in line:
                table = False
            elif not table and i + 1 < len(lines) and _is_separator(lines[i + 1], len(table_cells(line))):
                table = True
                separator = i + 1
            if table:
                line = " ".join(table_cells(line))
            line = _MARKS.sub(lambda m: m[1] or "", _PREFIX.sub("", line))
        out.append(line)
    return " ".join(out)


def visible(role: str, parts: list[dict]) -> Iterator[tuple[str, str]]:
    """Only fields displayed by the session reader. Never combine two parts or search their metadata."""
    for part in parts:
        kind = part.get("type")
        if kind == "text":
            text = part["text"]
            yield "text", normalize(_words(text) if role == "assistant" else text)
        elif kind in ("image", "file") or (role == "assistant" and kind == "video"):
            for field in ("name", "caption"):
                if part.get(field):
                    yield field, normalize(part[field])
        elif role == "assistant" and kind == "web_media" and part.get("title"):
            yield "title", normalize(part["title"])


def _excerpt(text: str, needle: str) -> dict[str, str] | None:
    folded = text.casefold()
    start = folded.find(needle)
    if start == -1:
        return None
    end = start + len(needle)
    if len(folded) != len(text):
        # A character like ß can occupy two positions in the folded text.
        positions = [i for i, char in enumerate(text) for _ in char.casefold()]
        start, end = positions[start], positions[end - 1] + 1
    return {
        "left": ("…" if start > 60 else "") + text[max(0, start - 60) : start],
        "match": text[start:end],
        "right": text[end : end + 60] + ("…" if len(text) > end + 60 else ""),
    }


def _scan(rows: Sequence, needle: str, boundary: int, limit: int, budget: int) -> tuple[list[dict], int, int]:
    hits = []
    for count, row in enumerate(rows, 1):
        budget -= len(row.body)
        for field, text in visible(row.role, json.loads(row.body)):
            if excerpt := _excerpt(text, needle):
                hits.append(
                    dict(
                        id=row.id,
                        session=row.session_id,
                        at=row.created_at.isoformat(),
                        role=row.role,
                        current=row.id >= boundary,
                        field=field,
                        **excerpt,
                    )
                )
                break
        if len(hits) == limit or budget <= 0:
            break
    return hits, count, budget


async def search(s: AsyncSession, agent: str, q: str, before: int | None, limit: int) -> dict[str, Any]:
    boundary = await chat_history.start(s, agent)
    m = ChatMessage
    # Fetch bytes, bypassing the driver's JSON decoder on the event loop.
    query = select(m.id, m.session_id, m.created_at, m.role, func.convert_to(cast(m.parts, Text), "UTF8").label("body"))
    query = query.where(
        m.agent_id == agent,
        m.session_id.is_not(None),
        m.role.in_(("user", "assistant")),
        m.status.in_(("done", "stopped", "interrupted", "failed")),
    ).order_by(m.id.desc())
    hits: list[dict] = []
    scanned_to = None
    needle = q.casefold()
    remaining, budget = MAX_ROWS, MAX_BYTES
    while remaining and budget > 0 and len(hits) < limit:
        batch = query if before is None else query.where(m.id < before)
        size = min(BATCH, remaining)
        rows = (await s.execute(batch.limit(size + 1))).all()
        if not rows:
            before = None
            break
        found, count, budget = await asyncio.to_thread(_scan, rows[:size], needle, boundary, limit - len(hits), budget)
        hits.extend(found)
        remaining -= count
        last = rows[count - 1]
        scanned_to = last.created_at.isoformat()
        before = last.id if count < len(rows) else None
        if before is None:
            break
    return {"hits": hits, "before": before, "scanned_to": scanned_to}
