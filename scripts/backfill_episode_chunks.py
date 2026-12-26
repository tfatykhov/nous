"""One-shot F067 backfill: chunk + embed transcripts for episodes that
don't yet have chunks.

When ``NOUS_EPISODE_CHUNKS_ENABLED`` is flipped on in an existing
deployment, only NEW episodes get chunked — the ingest hook fires inside
``EpisodeSummarizer.summarize_episode`` which early-returns for already-
summarized episodes. This script processes the backlog.

It uses the same chunking + embedding path as the live hook
(``_chunk_and_store_transcript``):

- ``chunk_text()`` with ``settings.episode_chunk_size`` / ``overlap`` /
  ``min_transcript_chars``, or ``chunk_transcript()`` when
  ``NOUS_EPISODE_CHUNK_TURN_AWARE`` is on (H-7). The flag applies to normal
  runs only: ``--repair-dialogue`` always rebuilds with ``chunk_text()``.
- ``EmbeddingProvider.embed_batch`` for batched embedding
- idempotency from the ``source_kind='dialogue'`` existence check under the
  episode's advisory lock (indexes are MAX+1-allocated)

``--repair-dialogue`` must NOT be used until PR-J (graph hygiene) lands. It
hard-deletes an episode's dialogue chunks and rebuilds them under new ids. It
deletes the graph edges of the old chunks in the same transaction, so the
F070 chunk edges are lost and the rebuilt chunks have none until the
densifier relinks them. So a re-chunk of already-chunked episodes (H-7's
back catalogue) waits for PR-J too; a normal run touches only episodes with
no dialogue chunks.

Failure semantics match the live path: when ``embed_batch`` fails for an
episode, the script ABORTS that episode's chunk insert (no NULL-embedding
rows persisted) and increments ``embed_failures``. A later re-run will
retry the same episode because NOT EXISTS still matches.

Usage:
    # Dry-run / count
    uv run python scripts/backfill_episode_chunks.py --dry-run

    # Single agent
    uv run python scripts/backfill_episode_chunks.py --agent-id nous-default

    # All agents
    uv run python scripts/backfill_episode_chunks.py

Hard deletes leave edges: brain.graph_edges has no foreign key to its endpoints,
so delete a row's edges with the row (F053 now collects any left behind).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
from dataclasses import dataclass

from nous.brain.vector_slot import slot as vector_slot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("chunk_backfill")

EPISODE_BATCH = 50  # How many episodes to claim per outer loop iteration.


@dataclass
class Stats:
    episodes_seen: int = 0
    episodes_processed: int = 0
    episodes_skipped_short: int = 0
    chunks_written: int = 0
    embed_failures: int = 0


async def _next_batch(
    db, agent_id: str | None, limit: int,
    exclude_ids: set[str] | None = None,
    repair: bool = False,
) -> list[tuple[str, str, str]]:
    """Return up to ``limit`` (episode_id, agent_id, transcript) tuples
    for episodes that have a non-null transcript and no dialogue chunks.

    NOT EXISTS naturally skips episodes whose chunks were just inserted by
    the previous iteration. ``exclude_ids`` removes episodes already
    attempted this run BEFORE the LIMIT applies (codex P1, round 3): the
    stable created_at ordering otherwise keeps permanently-failing oldest
    episodes at the front of every batch, starving everything behind them.
    """
    from sqlalchemy import bindparam
    from sqlalchemy import text as sa_text
    where = "e.transcript IS NOT NULL AND length(trim(e.transcript)) > 0"
    params: dict = {"limit": limit}
    if agent_id is not None:
        where += " AND e.agent_id = :a"
        params["a"] = agent_id
    exclude_clause = ""
    if exclude_ids:
        exclude_clause = "AND e.id::text NOT IN :excl "
        params["excl"] = list(exclude_ids)
    # repair mode inverts the predicate: target episodes WITH dialogue
    # chunks (possibly partial — see --repair-dialogue help).
    exists_op = "EXISTS" if repair else "NOT EXISTS"
    stmt = sa_text(
        f"SELECT e.id::text, e.agent_id, e.transcript "
        f"FROM heart.episodes e "
        f"WHERE {where} "
        f"  AND {exists_op} ("
        f"    SELECT 1 FROM heart.episode_chunks ec WHERE ec.episode_id = e.id"
        f"      AND ec.source_kind = 'dialogue'"
        f"  ) "
        f"{exclude_clause}"
        f"ORDER BY e.created_at "
        f"LIMIT :limit"
    )
    if exclude_ids:
        stmt = stmt.bindparams(bindparam("excl", expanding=True))
    async with db.session() as s:
        rows = (await s.execute(stmt, params)).all()
    return [(r[0], r[1], r[2]) for r in rows]


async def _process_episode(
    db, embedder, settings,
    episode_id: str, agent_id: str, transcript: str,
    stats: Stats,
    repair: bool = False,
) -> bool:
    """Chunk + embed + insert for one episode. Mirrors the failure
    semantics of ``_chunk_and_store_transcript`` — abort on embed
    failure rather than persist NULL-embedding rows.

    ``repair=True`` (codex P1, round 4): the episode HAS dialogue chunks
    but they may be incomplete — the pre-fix F069/F067 index collision
    destroyed transcript chunks whose indexes overlapped a document range,
    leaving only the suffix. The transcript is the source of truth, so
    repair deletes the existing dialogue chunks under the advisory lock
    and rebuilds the full set."""
    from sqlalchemy import text as sa_text

    from nous.heart.chunking import chunk_text, chunk_transcript

    # H-7: a normal run chunks like the live hook; a repair rebuilds what the
    # window chunker produced.
    turn_aware = getattr(settings, "episode_chunk_turn_aware", False) and not repair
    chunks = (chunk_transcript if turn_aware else chunk_text)(
        transcript,
        chunk_size=settings.episode_chunk_size,
        overlap=settings.episode_chunk_overlap,
        min_chars=settings.episode_chunk_min_transcript_chars,
    )
    if not chunks:
        stats.episodes_skipped_short += 1
        return False

    try:
        vectors = await embedder.embed_batch(chunks)
    except Exception:
        logger.warning(
            "embed_batch failed for episode %s (agent_id=%s, %d chunks) — "
            "skipping; will retry on next run",
            episode_id, agent_id, len(chunks), exc_info=True,
        )
        stats.embed_failures += 1
        return False
    if len(vectors) != len(chunks):
        logger.warning(
            "embedder returned %d vectors for %d chunks (episode %s); skipping",
            len(vectors), len(chunks), episode_id,
        )
        stats.embed_failures += 1
        return False

    written = 0
    async with db.session() as s:
        # Audit E1 parity (2026-06-09): serialize with ingest_document /
        # the live summarizer via the same episode-scoped advisory lock and
        # allocate from MAX+1 — a concurrent ingest_document on the same
        # episode otherwise collides on (episode_id, chunk_index) and
        # DO NOTHING silently destroys rows. Also re-check the dialogue-
        # chunk existence under the lock (the batch query ran lock-free).
        await s.execute(
            sa_text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"ingest_document:{episode_id}"},
        )
        if repair:
            # Rebuild from the transcript: drop the (possibly partial)
            # dialogue set; document/code chunks are untouched.
            # codex P2: graph_edges endpoints are polymorphic with no FK —
            # edges referencing the deleted chunk UUIDs would dangle forever
            # (rebuilt chunks get new ids), feeding ghost nodes to spreading
            # activation and density. Delete them in the same transaction.
            await s.execute(sa_text(
                "DELETE FROM brain.graph_edges ge "
                "WHERE (ge.source_type = 'chunk' AND ge.source_id IN ("
                "        SELECT id FROM heart.episode_chunks "
                "        WHERE agent_id = :agent_id AND episode_id = :ep "
                "          AND source_kind = 'dialogue')) "
                "   OR (ge.target_type = 'chunk' AND ge.target_id IN ("
                "        SELECT id FROM heart.episode_chunks "
                "        WHERE agent_id = :agent_id AND episode_id = :ep "
                "          AND source_kind = 'dialogue'))"
            ), {"agent_id": agent_id, "ep": episode_id})
            await s.execute(sa_text(
                "DELETE FROM heart.episode_chunks "
                "WHERE agent_id = :agent_id AND episode_id = :ep "
                "  AND source_kind = 'dialogue'"
            ), {"agent_id": agent_id, "ep": episode_id})
        else:
            already = await s.execute(sa_text(
                "SELECT 1 FROM heart.episode_chunks "
                "WHERE agent_id = :agent_id AND episode_id = :ep "
                "  AND source_kind = 'dialogue' LIMIT 1"
            ), {"agent_id": agent_id, "ep": episode_id})
            if already.first() is not None:
                await s.commit()  # release the advisory lock
                stats.episodes_processed += 1
                return True
        next_idx = int((await s.execute(sa_text(
            "SELECT COALESCE(MAX(chunk_index), -1) + 1 "
            "FROM heart.episode_chunks "
            "WHERE agent_id = :agent_id AND episode_id = :ep"
        ), {"agent_id": agent_id, "ep": episode_id})).scalar() or 0)
        live = await vector_slot(s, agent_id, *vectors, write=True)
        for offset, (content, vec) in enumerate(zip(chunks, vectors)):
            if not vec:
                continue
            vec_lit = "[" + ",".join(f"{v:.6f}" for v in vec) + "]"
            await s.execute(sa_text(live.sql(
                "INSERT INTO heart.episode_chunks "
                "(agent_id, episode_id, chunk_index, content, @vector) "
                "VALUES (:agent_id, :ep, :idx, :content, CAST(:vec AS vector)) "
                "ON CONFLICT (episode_id, chunk_index) DO NOTHING"
            )), {
                "agent_id": agent_id, "ep": episode_id,
                "idx": next_idx + offset, "content": content, "vec": vec_lit,
            })
            written += 1
        await s.commit()
    stats.episodes_processed += 1
    stats.chunks_written += written
    return True


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--agent-id", default=None,
        help="Process only this agent_id. Default: every agent in heart.episodes.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Count eligible episodes (transcript IS NOT NULL, no chunks yet); no API calls.",
    )
    parser.add_argument(
        "--limit", type=int, default=0,
        help="Cap total episodes processed (0 = all). Useful for cost-bounded smoke runs.",
    )
    parser.add_argument(
        "--repair-dialogue", action="store_true",
        help=(
            "Target episodes that HAVE dialogue chunks and rebuild them from "
            "the transcript (delete + re-chunk under the episode advisory "
            "lock). Use to repair episodes whose dialogue set is incomplete — "
            "e.g. damaged by the pre-fix F069/F067 chunk-index collision, "
            "which destroyed every transcript chunk overlapping a document "
            "index range while leaving the suffix (codex P1, PR #495). "
            "DO NOT USE until PR-J (graph hygiene) lands: the rebuilt chunks "
            "get new ids and the old chunks' graph edges are deleted with "
            "them. Always rebuilds with the window chunker "
            "(ignores NOUS_EPISODE_CHUNK_TURN_AWARE)."
        ),
    )
    args = parser.parse_args()

    from sqlalchemy import text as sa_text

    from nous.brain.rebuild import load_for_script
    from nous.config import Settings
    from nous.storage.database import Database

    settings = Settings()
    db = Database(settings)
    await db.connect()

    # Pre-flight: count what's eligible
    where = "e.transcript IS NOT NULL AND length(trim(e.transcript)) > 0"
    pre_params: dict = {}
    if args.agent_id:
        where += " AND e.agent_id = :a"
        pre_params["a"] = args.agent_id
    async with db.session() as s:
        # codex P1 (round 3): same source-kind predicate as _next_batch —
        # an unqualified NOT EXISTS counted doc/code-chunk-only episodes as
        # ineligible and exited before _next_batch could backfill them.
        # Repair mode inverts the predicate to match its batch query.
        pre_exists = "EXISTS" if args.repair_dialogue else "NOT EXISTS"
        eligible = (await s.execute(sa_text(
            f"SELECT COUNT(*) FROM heart.episodes e "
            f"WHERE {where} AND {pre_exists} ("
            f"  SELECT 1 FROM heart.episode_chunks ec WHERE ec.episode_id = e.id"
            f"    AND ec.source_kind = 'dialogue'"
            f")"
        ), pre_params)).scalar()

    print()
    print("=" * 60)
    print("F067 episode-chunk backfill")
    print("=" * 60)
    print(f"  Eligible episodes:   {eligible}")
    print(f"  Agent filter:        {args.agent_id or '(all agents)'}")
    print(f"  Chunk size / overlap: {settings.episode_chunk_size} / {settings.episode_chunk_overlap}")
    turn_aware = getattr(settings, "episode_chunk_turn_aware", False) and not args.repair_dialogue
    print(f"  Chunker:             {'turn-aware (H-7)' if turn_aware else 'window'}")
    print(f"  Min transcript chars: {settings.episode_chunk_min_transcript_chars}")
    print("  Embedder:            saved model for each agent")
    print(f"  Dry run:             {args.dry_run}")
    if args.limit:
        print(f"  Limit:               {args.limit}")
    print()

    if args.dry_run or eligible == 0:
        await db.disconnect()
        return 0

    providers = {}
    stats = Stats()

    try:
        # codex P1 (PR #495): episodes that fail without inserting a chunk
        # (too-short transcript, repeated embed failure, vector-count
        # mismatch) stay eligible — without exclusion one bad episode loops
        # the run forever (unbounded API retries). Attempt each episode at
        # most once per run, excluded in SQL BEFORE the batch LIMIT so
        # failing oldest rows can't starve everything behind them
        # (codex round 3). Cross-run retry semantics are unchanged.
        attempted: set[str] = set()
        while True:
            if args.limit and stats.episodes_seen >= args.limit:
                break
            remaining_budget = (
                args.limit - stats.episodes_seen if args.limit else EPISODE_BATCH
            )
            batch_size = min(EPISODE_BATCH, remaining_budget)
            batch = await _next_batch(
                db, args.agent_id, batch_size, exclude_ids=attempted,
                repair=args.repair_dialogue,
            )
            if not batch:
                if attempted:
                    logger.info(
                        "Run complete: %d episode(s) attempted; any without "
                        "a dialogue chunk failed this run (see logs above) "
                        "and will be retried on the next run",
                        len(attempted),
                    )
                break
            for episode_id, agent_id, transcript in batch:
                stats.episodes_seen += 1
                if agent_id not in providers:
                    providers[agent_id] = await load_for_script(db, settings, agent_id)
                embedder = providers[agent_id]
                if not embedder:
                    raise SystemExit("Choose an embedding model for this agent first.")
                handled = await _process_episode(
                    db, embedder, settings,
                    episode_id, agent_id, transcript,
                    stats,
                    repair=args.repair_dialogue,
                )
                # codex P2 (round 5): only FAILED episodes need exclusion —
                # successes self-exclude via the NOT EXISTS predicate, so
                # accumulating them made the expanding bind grow by 50 ids
                # per batch (quadratic, and eventually over the driver's
                # parameter limit). Repair mode keeps every processed id:
                # a repaired episode still matches its EXISTS predicate.
                if args.repair_dialogue or not handled:
                    attempted.add(episode_id)
            logger.info(
                "Progress: seen=%d processed=%d short=%d failures=%d chunks=%d",
                stats.episodes_seen, stats.episodes_processed,
                stats.episodes_skipped_short, stats.embed_failures,
                stats.chunks_written,
            )
    finally:
        for embedder in providers.values():
            await embedder.close()
        await db.disconnect()

    print()
    print("=" * 60)
    print("Backfill complete")
    print("=" * 60)
    print(f"  episodes_processed:        {stats.episodes_processed}")
    print(f"  episodes_skipped_short:    {stats.episodes_skipped_short} (transcript < min_chars)")
    print(f"  chunks_written:            {stats.chunks_written}")
    print(f"  embed_failures:            {stats.embed_failures}")
    print(f"  episodes_seen_total:       {stats.episodes_seen}")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
