"""One-off: recreate missing ``contradicts`` edges from ``heart.facts.contradiction_of``. Dry run by default.

The sleep dead-edge prune removed 128 of 135 such edges (a fact went inactive). Run this only after
``graph_prune_keep_history_enabled`` and ``graph_skip_inactive_walk_enabled`` are on, or the next sleep deletes what it
wrote again. For each fact of the agent whose ``contradiction_of`` names another existing fact of the same agent, it
writes ``holder -> referenced fact`` (the live writers' direction), weight 1, through ``FactManager._create_graph_edge``
(the live writers' helper), unless a ``contradicts`` edge already joins the two facts in either direction. Two
pointers at each other give one edge. No confidence is touched.

It connects with the app's own settings (on a deployment with database roles, the ``nous_app`` login, which may
write ``brain.graph_edges``; the read-only ``nous_reader`` cannot). It prints aggregate counts only. With ``--apply``
it then reads the pairs back: a pair without an edge is a failure (exit 1). ``both_ways`` counts every valid pointer
pair, already linked or just written, with edges in both directions (a live writer raced, or an older write; reported,
not fixed). A second run adds zero.

Usage::

    uv run python scripts/ops/rebuild_contradicts_edges.py --agent-id nous-default            # dry run
    uv run python scripts/ops/rebuild_contradicts_edges.py --agent-id nous-default --apply
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from uuid import UUID

from sqlalchemy import text

from nous.config import Settings
from nous.heart.facts import FactManager
from nous.storage.database import Database

_POINTERS = text("""
    SELECT f.id AS holder, f.contradiction_of AS target, t.id IS NOT NULL AS target_exists
    FROM heart.facts f
    LEFT JOIN heart.facts t ON t.id = f.contradiction_of AND t.agent_id = f.agent_id
    WHERE f.agent_id = :a AND f.contradiction_of IS NOT NULL
    ORDER BY f.id
""")

_LINKED = text("""
    SELECT source_id, target_id FROM brain.graph_edges
    WHERE agent_id = :a AND relation = 'contradicts' AND source_type = 'fact' AND target_type = 'fact'
""")


async def _linked(session, agent_id: str) -> set[tuple[UUID, UUID]]:
    return {(r.source_id, r.target_id) for r in await session.execute(_LINKED, {"a": agent_id})}


def _both_ways(pairs: set[frozenset], linked: set[tuple[UUID, UUID]]) -> int:
    return sum((a, b) in linked and (b, a) in linked for a, b in map(tuple, pairs))


async def run(db: Database, agent_id: str, *, apply: bool) -> dict[str, int]:
    """Count (and with ``apply`` write and verify) the missing edges; returns the counts."""
    counts = dict.fromkeys(
        ("pointers", "self", "missing_fact", "already_linked", "to_add", "added", "raced", "failed", "both_ways"), 0
    )
    todo: list[tuple[UUID, UUID]] = []
    async with db.session() as session:
        linked = await _linked(session, agent_id)
        valid: set[frozenset] = set()  # unique pairs of two existing facts
        for r in await session.execute(_POINTERS, {"a": agent_id}):
            counts["pointers"] += 1
            pair = frozenset((r.holder, r.target))
            if r.holder == r.target:
                counts["self"] += 1
            elif not r.target_exists:
                counts["missing_fact"] += 1
            elif (r.holder, r.target) in linked or (r.target, r.holder) in linked or pair in valid:
                counts["already_linked"] += 1
                valid.add(pair)
            else:
                valid.add(pair)
                todo.append((r.holder, r.target))
        counts["to_add"] = len(todo)
        if not apply or not todo:
            counts["both_ways"] = _both_ways(valid, linked)
            return counts
        facts = FactManager(db, None, agent_id)
        for holder, target in todo:
            await facts._create_graph_edge(holder, target, "fact", "fact", "contradicts", 1.0, session)
        await session.commit()
    async with db.session() as session:
        after = await _linked(session, agent_id)
    for holder, target in todo:
        forward, back = (holder, target) in after, (target, holder) in after
        # raced: only the reverse edge is there, a live writer linked the pair first (explained, not a failure)
        counts["added" if forward else "raced" if back else "failed"] += 1
    counts["both_ways"] = _both_ways(valid, after)
    return counts


async def _main(agent_id: str, apply: bool) -> int:
    db = Database(Settings())
    await db.connect()
    try:
        counts = await run(db, agent_id, apply=apply)
    finally:
        await db.disconnect()
    print(("applied: " if apply else "dry run: ") + ", ".join(f"{k} {v}" for k, v in counts.items()))
    return 1 if counts["failed"] else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent-id", default=None, help="Agent to repair (default: NOUS_AGENT_ID).")
    parser.add_argument("--apply", action="store_true", help="Write the edges (default: count only).")
    args = parser.parse_args()
    sys.exit(asyncio.run(_main(args.agent_id or Settings().agent_id, args.apply)))


if __name__ == "__main__":
    main()
