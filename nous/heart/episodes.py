"""Episode management — what happened.

Manages episodic memory: starting, ending, linking, searching episodes.
All methods follow Brain's session injection pattern (P1-1).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nous.brain.vector_slot import slot as vector_slot
from nous.brain.embeddings import embed_query
from nous.utils import note_stage_error, text_overlap

from nous.brain.embeddings import _REEMBED_MAX_PER_CYCLE, EmbeddingProvider, reembed_rows
from nous.heart.result_memory import TRIGGER as SUBTASK_RESULT
from nous.heart.schemas import EpisodeDetail, EpisodeInput, EpisodeSummary
from nous.heart.search import has_vector_input, hybrid_search, hybrid_search_multi
from nous.storage.database import Database
from nous.storage.models import Episode, Event

logger = logging.getLogger(__name__)

# end_session() closes every non-trivial session as "success" before anyone has
# judged it. The summarizer's verdict replaces that placeholder. "informational"
# (or an unknown label) carries no verdict, so the stored outcome stays.
_SUMMARY_OUTCOMES = {"resolved": "success", "partial": "partial", "unresolved": "failure"}


def _store_verdict(episode: Episode, summary: dict) -> None:
    # A matching label alone is ambiguous: idle recovery and repair also write
    # partial. Remember only outcomes we assigned, never trust model metadata.
    old = episode.structured_summary
    owned = isinstance(old, dict) and old.get("_summary_outcome") == episode.outcome
    saved = summary.copy()
    saved.pop("_summary_outcome", None)
    saved.pop("_refresh_from", None)
    if episode.ended_at and episode.trigger != SUBTASK_RESULT and (
        episode.outcome == "success" or (owned and episode.outcome in ("partial", "failure"))
    ):
        verdict = summary.get("outcome")
        if isinstance(verdict, str):
            episode.outcome = _SUMMARY_OUTCOMES.get(verdict.strip().lower(), episode.outcome)
        if episode.outcome != "success":
            saved["_summary_outcome"] = episode.outcome
    episode.structured_summary = saved


class EpisodeManager:
    """Manages episodic memory — what happened."""

    # 006.2: Dedup window and threshold
    _DEDUP_WINDOW_MINUTES = 30
    _DEDUP_THRESHOLD = 0.80

    def __init__(
        self,
        db: Database,
        embeddings: EmbeddingProvider | None,
        agent_id: str,
    ) -> None:
        self.db = db
        self.embeddings = embeddings
        self.agent_id = agent_id

    # ------------------------------------------------------------------
    # Event helper
    # ------------------------------------------------------------------

    async def _emit_event(self, session: AsyncSession, event_type: str, data: dict) -> None:
        """Insert event in same session (P2-1)."""
        event = Event(
            agent_id=self.agent_id,
            event_type=event_type,
            data=data,
        )
        session.add(event)

    # ------------------------------------------------------------------
    # start()
    # ------------------------------------------------------------------

    async def start(
        self, input: EpisodeInput, session: AsyncSession | None = None, *, dedup: bool = True
    ) -> EpisodeDetail:
        """Start a new episode.

        With ``dedup`` on, a similar ongoing episode of the same ``session_id``
        is returned instead; an input without a session_id is never deduped.
        ``dedup=False`` always creates one, never reusing a similar ongoing
        episode: for a writer that must own the episode it closes.
        """
        if session is None:
            async with self.db.session() as session:
                result = await self._start(input, session, dedup=dedup)
                await session.commit()
                return result
        return await self._start(input, session, dedup=dedup)

    async def _start(self, input: EpisodeInput, session: AsyncSession, *, dedup: bool = True) -> EpisodeDetail:
        # 006.2: Dedup — check for similar ongoing episodes in recent window,
        # within the SAME session only. The caller maps the returned episode to
        # its session, so another session's episode would be closed by this
        # session's end_session. No session_id, no dedup.
        if dedup and input.session_id is not None:
            cutoff = datetime.now(UTC) - timedelta(minutes=self._DEDUP_WINDOW_MINUTES)
            recent_result = await session.execute(
                select(Episode).where(
                    Episode.agent_id == self.agent_id,
                    Episode.session_id == input.session_id,
                    Episode.ended_at.is_(None),  # ongoing = not ended
                    Episode.started_at >= cutoff,
                )
            )
            for existing_ep in recent_result.scalars().all():
                if text_overlap(existing_ep.summary or "", input.summary or "") > self._DEDUP_THRESHOLD:
                    logger.debug("Reusing existing episode %s (similar summary)", existing_ep.id)
                    reloaded = await self._get_episode_orm(existing_ep.id, session)
                    return self._to_detail(reloaded)

        # Generate embedding from title + summary
        embed_text = ""
        embedding = None
        if self.embeddings:
            embed_text = f"{input.title or ''} {input.summary}".strip()
            try:
                # fail_fast, unlike the other write paths: start() runs on a
                # session's first turn, which must not wait out the budget in
                # an outage. A NULL here is not lost: _end() re-embeds the
                # episode, and reembed_missing() catches it after close.
                embedding = await self.embeddings.embed(embed_text, fail_fast=True)
            except Exception:
                logger.warning("Embedding generation failed for episode start")

        live = await vector_slot(session, self.agent_id, write=True)
        embedding = await live.refresh(embedding, self.embeddings, embed_text)
        episode = Episode(
            agent_id=self.agent_id,
            title=input.title,
            summary=input.summary,
            detail=input.detail,
            frame_used=input.frame_used,
            trigger=input.trigger,
            participants=input.participants or None,
            tags=input.tags or None,
            **live.values(embedding),
            user_id=input.user_id,
            user_display_name=input.user_display_name,
            session_id=input.session_id,  # F022 follow-up
        )
        session.add(episode)
        await session.flush()

        await self._emit_event(session, "episode_started", {"episode_id": str(episode.id)})

        # Re-fetch with eager loading to avoid lazy-load MissingGreenlet
        episode = await self._get_episode_orm(episode.id, session)
        return self._to_detail(episode)

    # ------------------------------------------------------------------
    # update_summary()
    # ------------------------------------------------------------------

    async def update_summary(
        self, episode_id: UUID, summary: dict, session: AsyncSession | None = None
    ) -> None:
        """Store structured summary on episode."""
        if session is None:
            async with self.db.session() as session:
                await self._update_summary(episode_id, summary, session)
                await session.commit()
                return
        await self._update_summary(episode_id, summary, session)

    async def _update_summary(
        self, episode_id: UUID, summary: dict, session: AsyncSession
    ) -> None:
        stmt = select(Episode).where(Episode.id == episode_id)
        result = await session.execute(stmt)
        episode = result.scalar_one_or_none()
        if episode:
            # 008.3: Backfill text columns from structured summary
            if isinstance(summary, dict):
                _store_verdict(episode, summary)
                if summary.get("title"):
                    episode.title = summary["title"]
                if summary.get("summary"):
                    episode.summary = summary["summary"]
                if summary.get("key_points"):
                    episode.lessons_learned = summary["key_points"]
            else:
                episode.structured_summary = summary

            # 008.3: Refresh embedding with real content
            if self.embeddings:
                embed_text = f"{episode.title or ''} {episode.summary or ''}".strip()
                if embed_text:
                    try:
                        vector = await self.embeddings.embed(embed_text)
                        live = await vector_slot(session, self.agent_id, write=True)
                        await live.assign(episode, vector, self.embeddings)
                    except Exception:
                        logger.warning(
                            "Failed to refresh episode embedding after summary; keeping the old vector",
                            exc_info=True,
                        )

            await session.flush()

    # ------------------------------------------------------------------
    # bump_compaction_count()
    # ------------------------------------------------------------------

    async def bump_compaction_count(
        self, episode_id: UUID, session: AsyncSession | None = None
    ) -> None:
        """Increment compaction counter on an active episode.

        Note: Episode embedding is NOT refreshed here — it still reflects the
        initial session summary. EpisodeSummarizer refreshes it at session end
        via update_summary(). If the session ends abnormally, the embedding
        may be stale.
        """
        if session is None:
            async with self.db.session() as session:
                await self._bump_compaction_count(episode_id, session)
                await session.commit()
                return
        await self._bump_compaction_count(episode_id, session)

    async def _bump_compaction_count(
        self, episode_id: UUID, session: AsyncSession
    ) -> None:
        stmt = select(Episode).where(Episode.id == episode_id)
        result = await session.execute(stmt)
        episode = result.scalar_one_or_none()
        if episode is None:
            raise ValueError(f"Episode {episode_id} not found")
        episode.compaction_count = (episode.compaction_count or 0) + 1
        await session.flush()

    # ------------------------------------------------------------------
    # end()
    # ------------------------------------------------------------------

    async def end(
        self,
        episode_id: UUID,
        outcome: str,
        lessons_learned: list[str] | None = None,
        surprise_level: float | None = None,
        transcript: str | None = None,  # F025 P3-C
        session: AsyncSession | None = None,
    ) -> EpisodeDetail:
        """Close an episode with outcome and lessons."""
        if session is None:
            async with self.db.session() as session:
                result = await self._end(episode_id, outcome, lessons_learned, surprise_level, transcript, session)
                await session.commit()
                return result
        return await self._end(episode_id, outcome, lessons_learned, surprise_level, transcript, session)

    async def _end(
        self,
        episode_id: UUID,
        outcome: str,
        lessons_learned: list[str] | None,
        surprise_level: float | None,
        transcript: str | None,  # F025 P3-C
        session: AsyncSession,
    ) -> EpisodeDetail:
        episode = await self._get_episode_orm(episode_id, session)
        if episode is None:
            raise ValueError(f"Episode {episode_id} not found")

        now = datetime.now(UTC)
        episode.ended_at = now
        episode.duration_seconds = int((now - episode.started_at).total_seconds())
        episode.outcome = outcome
        episode.lessons_learned = lessons_learned
        episode.surprise_level = surprise_level
        episode.active = False  # 008.3: Mark episode as inactive on close

        # Sleep can summarize a still-live chat. Compare before replacing its
        # transcript. Only the appended turns still need fact extraction.
        saved = episode.structured_summary
        if isinstance(saved, dict) and outcome == "success" and episode.trigger != SUBTASK_RESULT:
            if transcript and transcript != episode.transcript:
                previous = episode.transcript or ""
                offset = len(previous) if transcript.startswith(previous) else len(transcript)
                episode.structured_summary = {**saved, "_refresh_from": offset}
            else:
                _store_verdict(episode, saved)
                episode.lessons_learned = saved.get("key_points") or lessons_learned
        elif isinstance(saved, dict) and "_summary_outcome" in saved:
            episode.structured_summary = {k: v for k, v in saved.items() if k != "_summary_outcome"}

        # F025 P3-C: Persist transcript
        if transcript:
            episode.transcript = transcript

        # P3-7: Regenerate embedding incorporating outcome + lessons
        if self.embeddings:
            embed_text = (
                f"{episode.title or ''} {episode.summary} {episode.outcome} {' '.join(episode.lessons_learned or [])}"
            ).strip()
            try:
                vector = await self.embeddings.embed(embed_text)
                live = await vector_slot(session, self.agent_id, write=True)
                await live.assign(episode, vector, self.embeddings)
            except Exception:
                logger.warning("Embedding regeneration failed for episode end")

        await session.flush()

        await self._emit_event(
            session,
            "episode_completed",
            {
                "episode_id": str(episode_id),
                "outcome": outcome,
                "duration": episode.duration_seconds,
            },
        )

        # Re-fetch with eager loading to avoid lazy-load MissingGreenlet
        episode = await self._get_episode_orm(episode_id, session)
        return self._to_detail(episode)

    # ------------------------------------------------------------------
    # reembed_missing() — H-5 backfill, run by the sleep cycle
    # ------------------------------------------------------------------

    async def reembed_missing(self, limit: int = _REEMBED_MAX_PER_CYCLE) -> int:
        """Embed up to ``limit`` closed episodes whose embedding is NULL.

        start() stores NULL when its embed fails. _end() and the summary
        update keep the vector they had when theirs fails, so a closed episode
        is NULL only when start()'s embed and every later one failed. A NULL
        hides the episode from vector search and the densifier until something
        re-embeds it. The text is the one _end() embeds (with a missing summary
        as empty, where _end() would embed the word "None"); the provider cuts
        it to its char cap. Newest first; failures are classified by
        reembed_rows (a rejected row is skipped, anything else stops the
        batch). No transaction is held while embedding. Returns the number
        re-embedded.
        """
        if not self.embeddings or limit <= 0:
            return 0
        async with self.db.session() as session:
            rows = (
                await session.execute(
                    select(Episode.id, Episode.title, Episode.summary, Episode.outcome, Episode.lessons_learned)
                    .where(
                        Episode.agent_id == self.agent_id,
                        Episode.ended_at.is_not(None),
                        (await vector_slot(session, self.agent_id)).orm(Episode).is_(None),
                        # F060.2 closes content-less rows as 'abandoned'; search
                        # excludes them, so a vector would serve nothing.
                        Episode.outcome.is_distinct_from("abandoned"),
                    )
                    .order_by(Episode.ended_at.desc())
                    .limit(limit)
                )
            ).all()

        vectors = await reembed_rows(
            self.embeddings,
            [
                (
                    row.id,
                    f"{row.title or ''} {row.summary or ''} {row.outcome or ''} "
                    f"{' '.join(row.lessons_learned or [])}".strip(),
                )
                for row in rows
            ],
            "Episode",
        )
        if vectors:
            async with self.db.session() as session:
                live = await vector_slot(session, self.agent_id, *vectors.values(), write=True)
                for episode_id, vector in vectors.items():
                    # Only fill a NULL: a vector written meanwhile is newer than ours.
                    await session.execute(
                        update(Episode)
                        .where(Episode.id == episode_id, live.orm(Episode).is_(None))
                        .values(**live.values(vector))
                    )
                await session.commit()
        return len(vectors)

    # ------------------------------------------------------------------
    # get()
    # ------------------------------------------------------------------

    async def get(self, episode_id: UUID, session: AsyncSession | None = None) -> EpisodeDetail | None:
        """Fetch a single episode by id."""
        if session is None:
            async with self.db.session() as session:
                return await self._get(episode_id, session)
        return await self._get(episode_id, session)

    async def _get(self, episode_id: UUID, session: AsyncSession) -> EpisodeDetail | None:
        episode = await self._get_episode_orm(episode_id, session)
        if episode is None:
            return None
        return self._to_detail(episode)

    # ------------------------------------------------------------------
    # list_recent()
    # ------------------------------------------------------------------

    async def list_recent(
        self,
        limit: int = 10,
        outcome: str | None = None,
        hours: int | None = None,
        session: AsyncSession | None = None,
    ) -> list[EpisodeSummary]:
        """List recent episodes ordered by started_at DESC."""
        if session is None:
            async with self.db.session() as session:
                return await self._list_recent(limit, outcome, hours, session)
        return await self._list_recent(limit, outcome, hours, session)

    async def _list_recent(
        self,
        limit: int,
        outcome: str | None,
        hours: int | None,
        session: AsyncSession,
    ) -> list[EpisodeSummary]:
        stmt = (
            select(Episode)
            .where(Episode.agent_id == self.agent_id)
            .where(Episode.ended_at.isnot(None))
            .order_by(Episode.started_at.desc())
            .limit(limit)
        )
        if hours is not None:
            cutoff = datetime.now(UTC) - timedelta(hours=hours)
            stmt = stmt.where(Episode.started_at >= cutoff)
        if outcome is not None:
            stmt = stmt.where(Episode.outcome == outcome)
        else:
            stmt = stmt.where(Episode.outcome != 'abandoned')

        result = await session.execute(stmt)
        episodes = result.scalars().all()

        return [
            EpisodeSummary(
                id=e.id,
                title=e.title,
                summary=e.summary,
                outcome=e.outcome,
                started_at=e.started_at,
                tags=e.tags or [],
                # Without this, consumers (recall_deep's hours listing) can only show the
                # legacy creation-time echo even for summarized episodes —
                # the recall_deep parent-episode path already COALESCEs to
                # structured_summary->>'summary' (tools.py, codex fix).
                # Guard against legacy pre-#525 rows where a bare-list summary
                # was persisted — a non-dict crashes EpisodeSummary validation
                # and takes down the whole batch (sleep-cycle procedure learner).
                structured_summary=e.structured_summary if isinstance(e.structured_summary, dict) else None,
                ended_at=e.ended_at,
            )
            for e in episodes
        ]

    # ------------------------------------------------------------------
    # list_all() — F021 dashboard browse mode
    # ------------------------------------------------------------------

    async def list_all(
        self,
        limit: int = 50,
        offset: int = 0,
        outcome: str | None = None,
        frame: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        sort: str = "started_at",
        order: str = "desc",
        session: AsyncSession | None = None,
    ) -> tuple[list[EpisodeSummary], int]:
        """Paginated episode list with filters (F021)."""
        if session is None:
            async with self.db.session() as session:
                return await self._list_all(limit, offset, outcome, frame, date_from, date_to, sort, order, session)
        return await self._list_all(limit, offset, outcome, frame, date_from, date_to, sort, order, session)

    async def _list_all(
        self, limit, offset, outcome, frame, date_from, date_to, sort, order, session,
    ) -> tuple[list[EpisodeSummary], int]:
        from sqlalchemy import func as sa_func

        conditions = [Episode.agent_id == self.agent_id]
        if outcome:
            conditions.append(Episode.outcome == outcome)
        if frame:
            conditions.append(Episode.frame_used == frame)
        if date_from:
            conditions.append(Episode.started_at >= date_from)
        if date_to:
            conditions.append(Episode.started_at <= date_to)

        count_q = select(sa_func.count()).select_from(Episode).where(*conditions)
        total = (await session.execute(count_q)).scalar() or 0

        # Sort — VALIDATE against allowlist to prevent attribute injection
        ALLOWED_SORTS = {"started_at", "ended_at", "outcome", "title"}
        if sort not in ALLOWED_SORTS:
            sort = "started_at"
        if order not in ("asc", "desc"):
            order = "desc"
        sort_col = getattr(Episode, sort)
        order_clause = sort_col.desc() if order == "desc" else sort_col.asc()

        q = select(Episode).where(*conditions).order_by(order_clause).limit(limit).offset(offset)
        result = await session.execute(q)
        episodes = list(result.scalars().all())

        # NOTE: There is NO `_to_summary` method in EpisodeManager.
        # list_recent() constructs EpisodeSummary inline (episodes.py:349-358).
        # Replicate the same inline construction here, adding structured_summary
        # for browser expand view:
        summaries = [
            EpisodeSummary(
                id=e.id,
                title=e.title,
                summary=e.summary,
                outcome=e.outcome,
                started_at=e.started_at,
                tags=e.tags or [],
                structured_summary=e.structured_summary if isinstance(e.structured_summary, dict) else None,
            )
            for e in episodes
        ]
        return summaries, total

    # ------------------------------------------------------------------
    # search()
    # ------------------------------------------------------------------

    async def search(
        self,
        query: str,
        limit: int = 10,
        session: AsyncSession | None = None,
        variant_pairs: list[tuple[str, list[float] | None]] | None = None,
        penalty_limit: int | None = None,
        stage_errors: dict[str, int] | None = None,
        stage_error_msgs: dict[str, str] | None = None,
        original_weighted: bool = False,
    ) -> list[EpisodeSummary]:
        """Hybrid search over episodes using search.py helper.

        Args:
            variant_pairs: F050 — when set with len > 1, routes through
                hybrid_search_multi for RRF fusion across query variants.
                Defaults to None (single-query path; backwards compatible).
            penalty_limit: Pins the RRF missing-leg penalty base so it stops
                tracking ``limit``. ``Heart.recall`` derives ``limit`` as
                ``limit * 2`` from an LLM-controlled parameter, so without
                this the penalty base — and every single-leg score — moves
                with whatever the model happened to request.
            stage_errors / stage_error_msgs: optional caller maps. A failed
                query embedding (the search then runs keyword-only, on another
                score scale) is counted under ``episode_embed_fallback``.
            original_weighted: C-4, forwarded to ``hybrid_search_multi``: the
                original query (``variant_pairs[0]``) gets half the
                cross-variant weight. Variant path only; default False.
        """
        if session is None:
            async with self.db.session() as session:
                return await self._search(
                    query,
                    limit,
                    session,
                    variant_pairs,
                    penalty_limit,
                    stage_errors=stage_errors,
                    stage_error_msgs=stage_error_msgs,
                    original_weighted=original_weighted,
                )
        return await self._search(
            query,
            limit,
            session,
            variant_pairs,
            penalty_limit,
            stage_errors=stage_errors,
            stage_error_msgs=stage_error_msgs,
            original_weighted=original_weighted,
        )

    async def _search(
        self,
        query: str,
        limit: int,
        session: AsyncSession,
        variant_pairs: list[tuple[str, list[float] | None]] | None = None,
        penalty_limit: int | None = None,
        stage_errors: dict[str, int] | None = None,
        stage_error_msgs: dict[str, str] | None = None,
        original_weighted: bool = False,
    ) -> list[EpisodeSummary]:
        # The variant fusion embeds each variant itself (the original is the
        # first), so the base query's vector is used only on the single path.
        use_variants = bool(variant_pairs) and len(variant_pairs) > 1
        embedding = None
        embed_exc: Exception | None = None
        if self.embeddings and not use_variants:
            try:
                embedding = await embed_query(self.embeddings, query, fail_fast=True)
            except Exception as exc:
                logger.warning("Embedding generation failed for episode search")
                embed_exc = exc

        # Audit HT-1 (2026-06-09): episode hybrid search was structurally dead.
        # For episodes `active` is a LIFECYCLE flag — _end() sets active=False
        # on close — not a soft-delete marker, so the default active_filter=true
        # excluded every closed episode (the only ones worth recalling). And
        # `outcome != 'abandoned'` is NULL (→ excluded) for ongoing/recovered
        # episodes by SQL 3-valued logic. Together they excluded ALL episodes.
        #
        # Fix (refined per codex P1): active_filter=False, but DON'T blanket-
        # include every inactive row — the trivial-session path soft-deletes
        # noise via deactivate_episode (active=false, ended_at=NULL). Include
        # ongoing (active=true) OR genuinely-closed (ended_at IS NOT NULL) rows,
        # which excludes deactivated-but-unfinished noise; still drop only
        # literal 'abandoned' via IS DISTINCT FROM so NULL-outcome rows pass.
        _episode_where = (
            "AND (t.active = true OR t.ended_at IS NOT NULL) "
            "AND t.outcome IS DISTINCT FROM 'abandoned'"
        )
        # A failed base embed is a keyword-only fallback only when the search
        # that runs has no vector: the variant fusion carries its own.
        if embed_exc is not None and not has_vector_input(use_variants, embedding, variant_pairs):
            note_stage_error(stage_errors, stage_error_msgs, "episode_embed_fallback", embed_exc)
        if use_variants:
            results = await hybrid_search_multi(
                session=session,
                table="heart.episodes",
                queries=variant_pairs,
                agent_id=self.agent_id,
                limit=limit,
                active_filter=False,
                extra_where=_episode_where,
                penalty_limit=penalty_limit,
                any_word_fallback=True,
                original_weighted=original_weighted,
            )
        else:
            results = await hybrid_search(
                session=session,
                table="heart.episodes",
                embedding=embedding,
                query_text=query,
                agent_id=self.agent_id,
                limit=limit,
                active_filter=False,
                extra_where=_episode_where,
                penalty_limit=penalty_limit,
                any_word_fallback=True,
            )

        if not results:
            return []

        # Fetch full episodes by IDs
        ids = [r[0] for r in results]
        scores = {r[0]: r[1] for r in results}

        ep_result = await session.execute(select(Episode).where(Episode.id.in_(ids)))
        episodes = {e.id: e for e in ep_result.scalars().all()}

        # Preserve search order
        return [
            EpisodeSummary(
                id=e.id,
                title=e.title,
                summary=e.summary,
                outcome=e.outcome,
                started_at=e.started_at,
                tags=e.tags or [],
                score=scores.get(e.id),
                session_id=e.session_id,
                active=e.active,
            )
            for eid in ids
            if (e := episodes.get(eid)) is not None
        ]

    # ------------------------------------------------------------------
    # deactivate()
    # ------------------------------------------------------------------

    async def deactivate(self, episode_id: UUID, session: AsyncSession | None = None) -> None:
        """Soft-delete an episode (set active=False)."""
        if session is None:
            async with self.db.session() as session:
                await self._deactivate(episode_id, session)
                await session.commit()
                return
        await self._deactivate(episode_id, session)

    async def _deactivate(self, episode_id: UUID, session: AsyncSession) -> None:
        episode = await self._get_episode_orm(episode_id, session)
        if episode:
            episode.active = False
            await session.flush()

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _get_episode_orm(self, episode_id: UUID, session: AsyncSession) -> Episode | None:
        """Fetch Episode ORM, scoped by agent_id."""
        result = await session.execute(
            select(Episode)
            .where(Episode.id == episode_id)
            .where(Episode.agent_id == self.agent_id)
        )
        return result.scalars().first()

    def _to_detail(self, episode: Episode) -> EpisodeDetail:
        """Convert ORM Episode to EpisodeDetail DTO."""
        return EpisodeDetail(
            id=episode.id,
            agent_id=episode.agent_id,
            title=episode.title,
            summary=episode.summary,
            detail=episode.detail,
            started_at=episode.started_at,
            ended_at=episode.ended_at,
            duration_seconds=episode.duration_seconds,
            frame_used=episode.frame_used,
            trigger=episode.trigger,
            participants=episode.participants or [],
            outcome=episode.outcome,
            surprise_level=episode.surprise_level,
            lessons_learned=episode.lessons_learned or [],
            tags=episode.tags or [],
            session_id=episode.session_id,
            active=episode.active,
            # Legacy bad-row guard (see list_recent): a non-dict structured_summary
            # would fail EpisodeDetail validation.
            structured_summary=episode.structured_summary if isinstance(episode.structured_summary, dict) else None,
            user_id=episode.user_id,
            user_display_name=episode.user_display_name,
            created_at=episode.created_at,
            compaction_count=episode.compaction_count or 0,
        )
