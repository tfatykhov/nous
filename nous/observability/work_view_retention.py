"""F108: the retention sweep of the work-view records.

``sweep_tool_calls`` deletes this agent's ``nous_system.tool_call_log`` and ``nous_system.agent_turn_log`` rows that
started more than ``NOUS_TOOL_CALL_RETENTION_DAYS`` days ago; ``sweep_model_calls`` deletes its
``nous_system.model_call_log`` rows that started more than ``NOUS_MODEL_CALL_RETENTION_DAYS`` days ago, and their
``model_call_attempt`` rows go with them (``ON DELETE CASCADE``), and its ``nous_system.tool_loading_watch`` rows (F120,
migration 124) of the same age; ``sweep_model_call_text`` deletes its
``nous_system.model_call_block_ref`` rows older than ``NOUS_MODEL_CALL_TEXT_RETENTION_DAYS`` days, then its
``nous_system.model_text_block`` rows that no call references and no store has used for an hour;
``sweep_tool_call_text`` sets ``tool_call_log.result_text`` (the full result of a call, migration 104) to NULL on rows
older than ``NOUS_MODEL_CALL_TEXT_RETENTION_DAYS`` days and keeps the rows. main.py runs each
once a day (``_work_view_retention_loop``): the first two while their log is on, the text one whatever its flag says,
so text turned off still goes on time (``has_model_call_text`` decides whether the loop starts with every log off).
All raise on failure; the loop logs it at WARNING. ``sweep_promise_gate_log`` (F111 PR B1) deletes the promise gate's
per-turn log past ``NOUS_PROMISE_GATE_LOG_RETENTION_DAYS``, in batches, on a loop of its own in main.py.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text

logger = logging.getLogger(__name__)

# Agent-scoped: the tables are, and the retention setting is per process, so an unscoped DELETE would let one agent
# remove the rows of another that keeps them longer. Both tables index (agent_id, started_at DESC) for this (migration
# 100).
_DELETE_TOOL_CALLS = text(
    "DELETE FROM nous_system.tool_call_log "
    "WHERE agent_id = :agent_id AND started_at < now() - make_interval(days => :d)"
)
_DELETE_TURNS = text(
    "DELETE FROM nous_system.agent_turn_log "
    "WHERE agent_id = :agent_id AND started_at < now() - make_interval(days => :d)"
)
# The same scoping, on (agent_id, started_at DESC) (migration 101). A minute bucket row starts at its minute.
_DELETE_MODEL_CALLS = text(
    "DELETE FROM nous_system.model_call_log "
    "WHERE agent_id = :agent_id AND started_at < now() - make_interval(days => :d)"
)
# F120: a watched call's row (migration 124) goes with its call: the same agent and age, right after it in a
# transaction of its own. No foreign key, so it is deleted by name. Indexed on (agent_id, started_at DESC).
_DELETE_WATCH_ROWS = text(
    "DELETE FROM nous_system.tool_loading_watch "
    "WHERE agent_id = :agent_id AND started_at < now() - make_interval(days => :d)"
)
# The full result (migration 104) goes by the text retention; the row and its preview stay. IS NOT NULL keeps the
# rowcount to the rows cleared. It uses (agent_id, started_at DESC) like the delete above.
_CLEAR_RESULT_TEXT = text(
    "UPDATE nous_system.tool_call_log SET result_text = NULL "
    "WHERE agent_id = :agent_id AND started_at < now() - make_interval(days => :d) AND result_text IS NOT NULL"
)
# The text (migration 102). A ref is as old as its call's text write; refs also go with their call (ON DELETE CASCADE).
_DELETE_TEXT_REFS = text(
    "DELETE FROM nous_system.model_call_block_ref "
    "WHERE agent_id = :agent_id AND created_at < now() - make_interval(days => :d)"
)
# A block no call references and no store has used for an hour: a store touches every block it sends (created_at =
# now()), so it is "last used". The rows are locked in hash order, the order a store upserts them in, so a sweep and a
# store that share blocks wait for each other and never deadlock. A row a store touched while the sweep waited for it
# no longer matches when the lock is granted (Postgres rechecks the new row version), so a block a store is sending
# again is kept, and its new ref never meets a deleted block.
_DELETE_UNREFERENCED_BLOCKS = text(
    "WITH unused AS ("
    " SELECT b.agent_id, b.hash FROM nous_system.model_text_block b"
    " WHERE b.agent_id = :agent_id AND b.created_at < now() - interval '1 hour'"
    " AND NOT EXISTS (SELECT 1 FROM nous_system.model_call_block_ref r"
    " WHERE r.agent_id = b.agent_id AND r.block_hash = b.hash)"
    # Byte order (COLLATE "C"), as the store's Python sort of the hex hashes, whatever the database's collation.
    ' ORDER BY b.hash COLLATE "C" FOR UPDATE'
    ") "
    "DELETE FROM nous_system.model_text_block t USING unused u WHERE t.agent_id = u.agent_id AND t.hash = u.hash"
)
# F111 PR B1: the promise gate's per-turn log (migration 107), in batches so one sweep never holds a long lock. Indexed
# on (agent_id, created_at DESC). brain.commitments is never touched: the ledger is kept.
_DELETE_GATE_LOG_BATCH = text(
    "DELETE FROM nous_system.promise_gate_log WHERE id IN ("
    "SELECT id FROM nous_system.promise_gate_log "
    "WHERE agent_id = :agent_id AND created_at < now() - make_interval(days => :d) LIMIT :batch)"
)
# Whether the agent has any text: a ref names a block (foreign key), so the blocks alone answer (primary key prefix).
_TEXT_EXISTS = text("SELECT EXISTS (SELECT 1 FROM nous_system.model_text_block WHERE agent_id = :agent_id)")


async def sweep_tool_calls(database: Any, agent_id: str, days: int) -> dict[str, int]:
    """Delete ``agent_id``'s tool-call and turn rows that started more than ``days`` days ago, in one transaction.

    Returns the rows deleted per table. Raises ``ValueError`` for ``days`` below 1 (a zero-day interval would delete
    every row), and whatever the database raises (then nothing is deleted).
    """
    if days < 1:
        raise ValueError(f"tool-call retention must be at least 1 day, got {days}")
    params = {"agent_id": agent_id, "d": days}
    async with database.session() as session:
        calls = await session.execute(_DELETE_TOOL_CALLS, params)
        turns = await session.execute(_DELETE_TURNS, params)
        await session.commit()
    return {"tool_call_log": calls.rowcount, "agent_turn_log": turns.rowcount}


async def sweep_tool_call_text(database: Any, agent_id: str, days: int) -> dict[str, int]:
    """Set ``agent_id``'s ``tool_call_log.result_text`` to NULL on rows that started more than ``days`` days ago.
    The rows stay. Returns ``{"tool_call_log": rows cleared}``. Raises ``ValueError`` for ``days`` below 1 (a zero-day
    interval would clear every row), and whatever the database raises (then nothing is cleared).
    """
    if days < 1:
        raise ValueError(f"tool-call text retention must be at least 1 day, got {days}")
    async with database.session() as session:
        cleared = await session.execute(_CLEAR_RESULT_TEXT, {"agent_id": agent_id, "d": days})
        await session.commit()
    return {"tool_call_log": cleared.rowcount}


async def sweep_model_routes(database: Any, agent_id: str, days: int) -> int:
    """Route failures exist even with the detailed model log off."""
    if days < 1:
        raise ValueError("Model route retention must be at least one day")
    async with database.session() as session:
        deleted = await session.execute(
            text("DELETE FROM nous_system.model_route_events "
                 "WHERE agent_id = :agent_id AND at < now() - make_interval(days => :d)"),
            {"agent_id": agent_id, "d": days},
        )
        await session.commit()
        return deleted.rowcount


async def sweep_model_calls(database: Any, agent_id: str, days: int) -> dict[str, int]:
    """Delete ``agent_id``'s model-call rows (calls and minute buckets) that started more than ``days`` days ago;
    their attempt rows go with them (``ON DELETE CASCADE``). Its tool-loading watch rows (F120) of the same age are
    deleted after that, in a transaction of their own: a fault there is logged and never keeps the model-call rows.

    Returns the rows deleted per table (the cascaded attempts are not counted; 0 watch rows when their delete failed).
    Raises ``ValueError`` for ``days`` below 1 (a zero-day interval would delete every row), and whatever the database
    raises for the model-call rows (then nothing is deleted).
    """
    if days < 1:
        raise ValueError(f"model-call retention must be at least 1 day, got {days}")
    params = {"agent_id": agent_id, "d": days}
    async with database.session() as session:
        calls = await session.execute(_DELETE_MODEL_CALLS, params)
        await session.commit()
    watched = 0
    try:
        async with database.session() as session:
            watched = (await session.execute(_DELETE_WATCH_ROWS, params)).rowcount
            await session.commit()
    except Exception as exc:
        logger.warning("F120: deleting old tool-loading watch rows failed (%s); they stay", type(exc).__name__)
    return {"model_call_log": calls.rowcount, "tool_loading_watch": watched}


async def sweep_model_call_text(database: Any, agent_id: str, days: int) -> dict[str, int]:
    """Delete ``agent_id``'s model-call text refs older than ``days`` days, then its text blocks that no call
    references and that no store has used for an hour, in one transaction. The ``model_call_log`` rows are untouched.

    Returns the rows deleted per table. Raises ``ValueError`` for ``days`` below 1 (a zero-day interval would delete
    every ref), and whatever the database raises (then nothing is deleted).
    """
    if days < 1:
        raise ValueError(f"model-call text retention must be at least 1 day, got {days}")
    async with database.session() as session:
        refs = await session.execute(_DELETE_TEXT_REFS, {"agent_id": agent_id, "d": days})
        blocks = await session.execute(_DELETE_UNREFERENCED_BLOCKS, {"agent_id": agent_id})
        await session.commit()
    return {"model_call_block_ref": refs.rowcount, "model_text_block": blocks.rowcount}


async def has_model_call_text(database: Any, agent_id: str) -> bool:
    """Whether ``agent_id`` has any model-call text stored (one EXISTS query). Raises whatever the database raises."""
    async with database.session() as session:
        return bool((await session.execute(_TEXT_EXISTS, {"agent_id": agent_id})).scalar())


async def sweep_promise_gate_log(database: Any, agent_id: str, days: int, batch: int = 5000) -> dict[str, int]:
    """F111 PR B1: delete ``agent_id``'s ``nous_system.promise_gate_log`` rows older than ``days`` days, ``batch`` rows
    per transaction until none is left. ``brain.commitments`` is never read or changed.

    Returns the rows deleted. Raises ``ValueError`` for ``days`` below 1 (a zero-day interval would delete every row),
    and whatever the database raises (the batches committed before it stay deleted).
    """
    if days < 1:
        raise ValueError(f"promise gate log retention must be at least 1 day, got {days}")
    total = 0
    while True:
        async with database.session() as session:
            result = await session.execute(_DELETE_GATE_LOG_BATCH, {"agent_id": agent_id, "d": days, "batch": batch})
            await session.commit()
        total += result.rowcount
        if result.rowcount < batch:
            return {"promise_gate_log": total}
