"""Connect one retrieval to its stored model request without recording another copy."""

import json
from datetime import timedelta
from typing import Any

from sqlalchemy import text

from nous.api.tool_classes import google_tool
from nous.api.work_view_dashboard import _set_timeout
from nous.observability.model_calls import MAIN_LOOP_PURPOSES, parse_system_sections

_TURN_PURPOSES = sorted(MAIN_LOOP_PURPOSES - {"action_gate", "reflection"})
_MEMORY = {
    "user_profile",
    "working_memory",
    "related_decisions",
    "relevant_facts",
    "entity_profiles",
    "session_profile",
    "known_procedures",
    "procedure_catalog",
    "recommended_procedures",
    "past_episodes",
    "recent_conversations",
}

# The same turn number can occur again after compaction. A later context build ends this
# window, even when the original call was never logged. Do not skip a call with missing text.
_NEXT_CALL = text("""
    SELECT c.id, c.model, c.purpose, c.started_at, c.input_total, c.output_tokens,
           c.input_uncached, c.cache_read, c.cache_write,
           c.started_at < now() - :days * interval '1 day' AS expired
    FROM nous_system.model_call_log c
    WHERE c.agent_id = :agent AND c.session_id = :sid AND c.turn_number = :turn
      AND c.started_at > :at AND c.purpose = ANY(:purposes)
      AND (:path <> 'context' OR cardinality(c.sections_present) > 0)
      AND NOT EXISTS (
          SELECT 1 FROM nous_system.retrieval_log r
          WHERE r.agent_id = c.agent_id AND r.session_id = c.session_id AND r.turn_number = c.turn_number
            AND r.path = 'context' AND r.id <> :entry AND r.timestamp > :at AND r.timestamp <= c.started_at
      )
    ORDER BY c.started_at LIMIT 2
""")


async def _missing(database, agent, sid, call, days):
    if days > 0 and call["expired"]:
        return "expired"
    # The recorder omits the private flag. Earlier turns' mail can still be in the messages.
    async with database.session() as session:
        await _set_timeout(session)
        tools = await session.execute(
            text("""SELECT DISTINCT tool_name FROM nous_system.tool_call_log
                    WHERE agent_id = :agent AND session_id = :sid AND started_at < :at"""),
            {"agent": agent, "sid": sid, "at": call["started_at"]},
        )
        if any(name == "read_email" or google_tool(name) for name in tools.scalars()):
            return "private_mail"
    return "not_recorded"


def _tool_result(messages: list[str], path: str, query: str) -> str | None:
    """Only the final assistant/tool exchange is evidence. Earlier messages can repeat the same query."""
    if len(messages) != 2:
        return None
    try:
        request, reply = map(json.loads, messages)
    except ValueError:  # a stored message cut at the recording limit
        return None
    if not all(isinstance(m, dict) and isinstance(m.get("content"), list) for m in (request, reply)):
        return None
    if request.get("role") != "assistant" or reply.get("role") != "user":
        return None
    uses = []
    for block in request["content"]:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        args = block.get("input")
        if not isinstance(args, dict):
            continue
        if path == "pipeline" and block.get("name") == "recall_deep" and query and args.get("query") == query:
            uses.append(block.get("id"))
        if path == "script" and block.get("name") == "run_python" and "recall_deep" in str(args.get("code")):
            uses.append(block.get("id"))
    if len(uses) != 1 or not uses[0]:
        return None
    results = [
        block.get("content")
        for block in reply["content"]
        if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") == uses[0]
    ]
    if len(results) != 1:
        return None
    result = results[0]
    if isinstance(result, str):
        return result
    if isinstance(result, list) and all(
        isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) for b in result
    ):
        return "".join(b["text"] for b in result)
    return None


async def _dream_marks(session, agent, entry_id, row):
    """Owner-only annotations for still eligible notes, separate from the recorded request."""
    from nous.cognitive.ledger_store import redact_output

    rows = await session.execute(
        text("""
            SELECT e.id AS event_id, e.data->>'mode' AS mode, f.id, f.content, d.situation,
                a.item->>'source' AS source, e.data->>'way' AS way, e.data->>'model' AS model,
                e.data->>'unavailable_model' AS unavailable_model, e.data->>'outcome' AS outcome,
                e.data->'candidates' AS candidates, e.data->'picks' AS picks,
                e.data->'elapsed_ms' AS elapsed_ms, e.data->'picker_ms' AS picker_ms
            FROM nous_system.events e
            LEFT JOIN LATERAL jsonb_array_elements(e.data->'added') WITH ORDINALITY AS a(item,ord)
                ON e.data->>'outcome'='ok'
            LEFT JOIN heart.fact_dreams d ON a.item->>'source'='dream'
                AND d.id=(a.item->>'dream_id')::uuid AND d.agent_id=e.agent_id
            LEFT JOIN heart.facts f ON f.id=(a.item->>'fact_id')::uuid AND f.agent_id=e.agent_id
                AND f.superseded_by IS NULL
                AND ((f.active AND (a.item->>'source'='search' OR d.fact_id=f.id OR f.id=ANY(d.also)))
                     OR (a.item->>'source'='forgotten' AND NOT f.active AND f.deactivation_reason='stale'))
            WHERE e.event_type IN ('dream_facts', 'forgotten_facts', 'wide_facts')
              AND e.agent_id=:agent AND e.session_id=:sid
              AND e.data->>'retrieval_id'=:entry AND e.data->>'turn_number'=:turn
            ORDER BY e.created_at, a.ord
        """),
        dict(agent=agent, sid=row.session_id, entry=entry_id, turn=str(row.turn_number)),
    )
    marks = {}
    pickers = {}
    for r in rows:
        group = marks  # Older events have no picker details.
        if r.way:
            group = pickers.setdefault(r.event_id, dict(
                way=r.way, mode=r.mode, model=r.model, outcome=r.outcome, unavailable_model=r.unavailable_model,
                candidates=r.candidates, picks=r.picks, picker_ms=r.picker_ms, elapsed_ms=r.elapsed_ms,
            ))
        if r.id is None:
            continue
        note = dict(mode=r.mode, fact_id=str(r.id), note=redact_output(r.content))
        if r.source in ("forgotten", "search"):
            group.setdefault(r.source, []).append(note)
        else:
            group.setdefault("dreams", []).append({**note, "situation": redact_output(r.situation)})
    if pickers:
        marks["pickers"] = list(pickers.values())
    return marks


async def _note_marks(session, agent, entry_id, row):
    from nous.cognitive.ledger_store import redact_output

    event = (
        await session.execute(
            text("""
            SELECT data, created_at FROM nous_system.events
            WHERE event_type='note_marks' AND agent_id=:agent AND session_id IS NOT DISTINCT FROM :sid
              AND data->>'retrieval_id'=:entry AND data->>'turn_number' IS NOT DISTINCT FROM :turn
        """),
            dict(
                agent=agent,
                sid=row.session_id,
                entry=entry_id,
                turn=str(row.turn_number) if row.turn_number is not None else None,
            ),
        )
    ).first()
    if not event or not event.data.get("marks"):
        return []

    # A later edit or a replacement must not be presented as the original text.
    items = event.data["marks"]
    rows = await session.execute(
        text("""
            SELECT f.id, f.content FROM heart.facts f
            JOIN heart.fact_shelf_life l ON l.fact_id=f.id AND l.agent_id=f.agent_id AND l.created_at<=:at
                AND l.content_hash=sha256(convert_to(f.content,'UTF8'))
            WHERE f.agent_id=:agent AND f.id=ANY(:ids) AND f.superseded_by IS NULL
                AND (f.active OR f.deactivation_reason='stale')
        """),
        dict(agent=agent, ids=[i["fact_id"] for i in items], at=event.created_at),
    )
    notes = {str(r.id): redact_output(r.content) for r in rows}
    return [
        dict(fact_id=i["fact_id"], note=notes[i["fact_id"]], life=i["life"], age=i["age"], mode=event.data["mode"])
        for i in items
        if i["fact_id"] in notes
    ]


async def _later_news(session, agent, entry_id, row):
    from nous.cognitive.ledger_store import redact_output

    rows = await session.execute(
        text("""
            SELECT e.data->>'mode' AS mode, a.item->'present' AS present, d.id AS dependent_id, d.content AS old,
                   n.id AS news_id, n.content AS news
            FROM nous_system.events e
            CROSS JOIN LATERAL jsonb_array_elements(e.data->'links') WITH ORDINALITY AS a(item,ord)
            JOIN heart.facts d ON d.id=(a.item->>'dependent_id')::uuid AND d.agent_id=e.agent_id
                AND d.superseded_by IS NULL AND (d.active OR d.deactivation_reason='stale')
            JOIN heart.facts n ON n.id=(a.item->>'news_id')::uuid AND n.agent_id=e.agent_id
                AND n.active AND n.superseded_by IS NULL
            WHERE e.event_type='later_news' AND e.agent_id=:agent AND e.session_id IS NOT DISTINCT FROM :sid
              AND e.data->>'retrieval_id'=:entry AND e.data->>'turn_number' IS NOT DISTINCT FROM :turn
            ORDER BY a.ord
        """),
        dict(
            agent=agent,
            sid=row.session_id,
            entry=entry_id,
            turn=str(row.turn_number) if row.turn_number is not None else None,
        ),
    )
    return [
        dict(
            mode=r.mode,
            present=r.present,
            dependent_id=str(r.dependent_id),
            old=redact_output(r.old),
            news_id=str(r.news_id),
            news=redact_output(r.news),
        )
        for r in rows
    ]


async def retrieval_sent(database, agent: str, entry_id: str, store, days: int) -> dict[str, Any] | None:
    async with database.session() as session:
        await _set_timeout(session)
        row = (
            await session.execute(
                text("""SELECT path, query, session_id, turn_number, timestamp FROM nous_system.retrieval_log
                    WHERE agent_id = :agent AND id = :id"""),
                {"agent": agent, "id": entry_id},
            )
        ).one_or_none()
        if row is None:
            return None
        marks = await _dream_marks(session, agent, entry_id, row) if row.path == "context" else {}
        if warnings := await _note_marks(session, agent, entry_id, row):
            marks["note_marks"] = warnings
        if news := await _later_news(session, agent, entry_id, row):
            marks["later_news"] = news
        if not store:
            return {**marks, "reason": "off"}
        # Older rows used the background INSERT time. Only a context may need to
        # reach back. A tool retrieval must never match the preceding exchange.
        lower = row.timestamp - timedelta(seconds=1) if row.path == "context" else row.timestamp
        calls = (
            (
                await session.execute(
                    _NEXT_CALL,
                    {
                        "agent": agent,
                        "sid": row.session_id,
                        "turn": row.turn_number,
                        "at": lower,
                        "entry": entry_id,
                        "purposes": _TURN_PURPOSES,
                        "path": row.path,
                        "days": days,
                    },
                )
            )
            .mappings()
            .all()
        )
    if not calls or (len(calls) == 2 and calls[0]["started_at"] == calls[1]["started_at"]):
        return {**marks, "reason": "not_found"}
    call = dict(calls[0])
    call_id = call["id"]
    # The text store opens its own sessions. Release the lookup connection before reading it.
    blocks = await store.load(call_id)
    if not blocks:
        return {**marks, "reason": await _missing(database, agent, row.session_id, call, days)}

    result = None
    if row.path != "context":
        result = _tool_result(blocks.get("messages", [])[-2:], row.path, row.query)
        if result is None:
            return {**marks, "reason": "not_found"}

    # One copy of each system block in the response. The memory view filters these same slices.
    sections = []
    for index, body in enumerate(blocks.pop("system", [])):
        ordered: list[tuple[str, str]] = []
        parse_system_sections(body, ordered=ordered)
        for name, value in ordered:
            sections.append(
                {
                    "name": name,
                    "text": value,
                    "memory": name in _MEMORY,
                    "tokens_est": len(value) // 4,
                    "block": index,
                }
            )

    call.pop("expired")
    call.update(id=str(call_id), started_at=call["started_at"].isoformat())
    return {**marks, "call": call, "sections": sections, "blocks": blocks, "result": result}
