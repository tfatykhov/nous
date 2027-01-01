"""Main Heart class — public API for the memory organ.

Composes all five managers (episodes, facts, procedures, censors,
working memory) and provides unified recall across memory types.

All methods delegate to managers, passing session through for
transaction injection (P1-1).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

if TYPE_CHECKING:
    from datetime import datetime

    from nous.heart.date_window import DateWindow
    from nous.heart.query_expansion import QueryExpander
    from nous.heart.residual_activation import ResidualActivator
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from nous.brain.embeddings import EmbeddingProvider, embed_query
from nous.brain.intentions import IntentionStore
from nous.brain.vector_slot import slot as vector_slot
from nous.config import Settings
from nous.events import Event, EventBus, emit_after_commit
from nous.heart.admission import AdmissionConfig, AdmissionController
from nous.heart.censors import CensorManager
from nous.heart.chat_transcript import ChatTranscript
from nous.heart.episodes import EpisodeManager
from nous.heart.facts import FactDeactivationReason, FactManager
from nous.heart.job_runs import JobRunReader
from nous.heart.procedures import ProcedureManager
from nous.heart.reranker import CROSS_ENCODER_AVAILABLE, cross_encoder_rerank
from nous.heart.result_inbox import ResultInboxStore
from nous.heart.result_memory import ResultMemoryWriter
from nous.heart.schedules import ScheduleManager
from nous.heart.schemas import (
    CensorDetail,
    CensorInput,
    CensorMatch,
    EpisodeDetail,
    EpisodeInput,
    EpisodeSummary,
    FactDetail,
    FactInput,
    FactRejected,
    FactSummary,
    JobLesson,
    OpenThread,
    ProcedureAttribution,
    ProcedureDetail,
    ProcedureInput,
    ProcedureOutcome,
    ProcedureSummary,
    ProcedureVersionDetail,
    RecallResult,
    WorkingMemoryItem,
    WorkingMemoryState,
    is_job_lesson,
)
from nous.heart.search import batch_fetch_embeddings, mmr_rerank
from nous.heart.subtasks import SubtaskManager
from nous.heart.working_memory import WorkingMemoryManager
from nous.runtime_config import RuntimeConfig
from nous.storage.database import Database
from nous.storage.models import ConversationState
from nous.utils import note_stage_error

logger = logging.getLogger(__name__)


class Heart:
    """Memory organ for Nous agents.

    Composes five manager classes for episodic, semantic, procedural,
    censor, and working memory. Provides unified recall with
    reciprocal rank fusion (RRF) for cross-type ranking.
    """

    def __init__(
        self,
        database: Database,
        settings: Settings,
        embedding_provider: EmbeddingProvider | None = None,
        owns_embeddings: bool = True,
    ) -> None:
        self.db = database
        self.settings = settings
        self.agent_id = settings.agent_id
        self._more_facts_tasks: set[asyncio.Task] = set()
        self._more_facts_slots = asyncio.Semaphore(2)
        self._more_facts_closed = False
        self.more_facts_dropped = 0
        self.dreaming = None  # Wired with the shared model client at startup.
        self._embeddings = embedding_provider
        self._owns_embeddings = owns_embeddings
        self.chat_transcript = ChatTranscript(database, settings.agent_id)  # F127

        # F023: Construct admission controller if enabled
        admission_controller = None
        if settings.admission_control_enabled:
            admission_config = AdmissionConfig(
                weights={
                    "utility": settings.admission_w_utility,
                    "confidence": settings.admission_w_confidence,
                    "novelty": settings.admission_w_novelty,
                    "recency": settings.admission_w_recency,
                    "type_prior": settings.admission_w_type_prior,
                },
                threshold=settings.admission_threshold,
                recency_lambda=settings.admission_recency_lambda,
                utility_llm_enabled=settings.admission_utility_llm_enabled,
                utility_llm_model=settings.admission_utility_model or settings.background_model,
                shadow_mode=settings.admission_shadow_mode,
                confidence_precision=settings.admission_confidence_precision,
            )
            # LLM client injected post-init (same pattern as EventBus)
            admission_controller = AdmissionController(config=admission_config)

        # Initialize managers
        self.episodes = EpisodeManager(database, embedding_provider, settings.agent_id)
        self.facts = FactManager(
            database,
            embedding_provider,
            settings.agent_id,
            admission_controller,
            settings=settings,  # F056 #377: enables fact_native_cosine_threshold tuning
        )
        self.procedures = ProcedureManager(
            database,
            embedding_provider,
            settings.agent_id,
            utility_boost=settings.procedure_utility_boost,
            utility_alpha=settings.procedure_utility_alpha,
            affinity_beta=settings.procedure_affinity_beta,
            min_activations_for_boost=settings.procedure_min_activations_for_boost,
            dedupe_enabled=settings.procedure_dedupe_enabled,
            dedupe_threshold=settings.procedure_dedupe_threshold,
            embed_evidence=settings.procedure_embed_evidence,
        )
        self.censors = CensorManager(
            database, embedding_provider, settings.agent_id, embed_text_mode=settings.censor_embed_text_mode,
        )
        self.working_memory = WorkingMemoryManager(database, settings.agent_id)
        self.subtasks = SubtaskManager(database, settings.agent_id)
        self.result_inbox = ResultInboxStore(database, settings.agent_id)  # F098
        self.intentions = IntentionStore(database, settings.agent_id)  # F099
        self.result_memory = ResultMemoryWriter(self)  # F098 Phase C
        self.schedules = ScheduleManager(database, settings.agent_id)
        self.job_runs = JobRunReader(database, settings.agent_id)

        # F022 Phase 2: Optional EventBus for fact_learned emission.
        # Injected post-construction in main.py (not a constructor param
        # to keep Heart's interface stable).
        self._bus: EventBus | None = None
        # Strong refs for fact_learned emits scheduled after a caller's commit.
        self._pending_emits: set[asyncio.Task] = set()

        # F050: Optional QueryExpander for multi-query expansion.
        # Wired via set_query_expander() in main.py (mirrors set_llm_client
        # pattern at facts.py:141). None when flag is off or test fixture
        # skipped wiring; _recall handles None as a no-op.
        self._query_expander: QueryExpander | None = None

        # F055: Optional ResidualActivator for cross-turn residual activation.
        # Wired via set_residual_activator() in main.py. None when flag is off;
        # _recall handles None as a no-op (boost branch skipped).
        self._residual_activator: ResidualActivator | None = None

        # F075 L3: date-window parser, wired in main.py (reuses the shared api_client).
        # None when flag is off or test fixture skipped wiring; recall handles None as a no-op.
        self.date_window_parser = None

    # ------------------------------------------------------------------
    # Lifecycle (P2-2)
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """Stop background fact checks and close the owned embedding client.

        Only closes the embedding provider if this Heart instance owns it
        (owns_embeddings=True). When Brain and Heart share a provider,
        the caller should set owns_embeddings=False.
        """
        self._more_facts_closed = True
        checks = tuple(self._more_facts_tasks)
        for check in checks:
            check.cancel()
        await asyncio.gather(*checks, return_exceptions=True)
        if self.dreaming is not None:
            await self.dreaming.close()
        await self.facts.close_replacements()
        if self._owns_embeddings and self._embeddings:
            await self._embeddings.close()

    async def watch_more_facts(self, compare: Callable[[], Awaitable[dict]]) -> None:
        """Schedule a read-only comparison after rendering. Two can run and twenty can wait."""
        if self._more_facts_closed:
            return
        if len(self._more_facts_tasks) >= 22:
            self.more_facts_dropped += 1
            logger.info("More facts queue full, dropped %d comparisons so far", self.more_facts_dropped)
            return
        task = asyncio.create_task(self._compare_facts(compare))
        self._more_facts_tasks.add(task)
        task.add_done_callback(self._more_facts_tasks.discard)

    async def _compare_facts(self, compare: Callable[[], Awaitable[dict]]) -> None:
        async with self._more_facts_slots:
            try:
                if self.settings.more_facts_mode != "shadow":
                    return
                started = time.monotonic()
                async with asyncio.timeout(30):
                    data = await compare()
                    if self.settings.more_facts_mode != "shadow":
                        return
                    data["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
                    async with self.db.session() as session:
                        await self.facts._emit_event(session, "more_facts", data)
                        await session.commit()
            except Exception as exc:
                logger.warning("More facts comparison failed (%s)", type(exc).__name__)

    async def __aenter__(self) -> Heart:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    # ==================================================================
    # Episodes
    # ==================================================================

    async def start_episode(
        self,
        input: EpisodeInput,
        session: AsyncSession | None = None,
        *,
        dedup: bool = True,
    ) -> EpisodeDetail:
        """Start a new episode. ``dedup=False`` never reuses a similar ongoing one."""
        return await self.episodes.start(input, session, dedup=dedup)

    async def end_episode(
        self,
        episode_id: UUID,
        outcome: str,
        lessons_learned: list[str] | None = None,
        surprise_level: float | None = None,
        transcript: str | None = None,  # F025 P3-C
        session: AsyncSession | None = None,
    ) -> EpisodeDetail:
        """Close an episode with outcome and lessons."""
        return await self.episodes.end(episode_id, outcome, lessons_learned, surprise_level, transcript, session)

    async def get_episode(self, episode_id: UUID, session: AsyncSession | None = None) -> EpisodeDetail:
        """Fetch a single episode. Raises ValueError if not found (P2-7)."""
        result = await self.episodes.get(episode_id, session)
        if result is None:
            raise ValueError(f"Episode {episode_id} not found")
        return result

    async def list_episodes(
        self,
        limit: int = 10,
        outcome: str | None = None,
        hours: int | None = None,
        session: AsyncSession | None = None,
    ) -> list[EpisodeSummary]:
        """List recent episodes."""
        return await self.episodes.list_recent(limit, outcome, hours=hours, session=session)

    async def list_episodes_paginated(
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
        """List episodes with pagination and filters (F021)."""
        return await self.episodes.list_all(
            limit,
            offset,
            outcome,
            frame,
            date_from,
            date_to,
            sort,
            order,
            session,
        )

    async def deactivate_episode(self, episode_id: UUID, session: AsyncSession | None = None) -> None:
        """Soft-delete a trivial episode."""
        await self.episodes.deactivate(episode_id, session=session)

    async def update_episode_summary(
        self, episode_id: UUID, summary: dict, session: AsyncSession | None = None
    ) -> None:
        """Store structured summary on episode."""
        await self.episodes.update_summary(episode_id, summary, session=session)

    async def bump_episode_compaction_count(self, episode_id: UUID, session: AsyncSession | None = None) -> None:
        """Increment compaction counter on episode."""
        await self.episodes.bump_compaction_count(episode_id, session=session)

    async def search_episodes(
        self,
        query: str,
        limit: int = 10,
        session: AsyncSession | None = None,
    ) -> list[EpisodeSummary]:
        """Search episodes."""
        return await self.episodes.search(query, limit, session)

    # ==================================================================
    # Facts
    # ==================================================================

    async def learn(
        self,
        input: FactInput,
        session: AsyncSession | None = None,
        encoded_frame: str | None = None,
        encoded_censors: list[str] | None = None,
        exclude_ids: list[UUID] | None = None,
        precomputed_embedding: list[float] | None = None,
        unjudged_ids: list[UUID] | None = None,
    ) -> FactDetail | FactRejected:
        """Store a new fact with deduplication.

        Args:
            input: Fact data.
            session: Optional DB session. With one, the ``fact_learned`` bus
                event is published only after that session commits.
            encoded_frame: Active frame when fact was learned (003.2).
            encoded_censors: Active censors when fact was learned (003.2).
            exclude_ids: Fact IDs to skip in the native-cosine dedup check.
                F377: lets the fact extractor exclude RRF hits its tiebreaker
                already judged DISTINCT, so Heart.learn's Leg-2 dedup can't
                silently re-merge them.
            precomputed_embedding: Pre-computed vector to use verbatim instead
                of calling the embedder.  Enables RC-2 batched ingest (Task 4).
            unjudged_ids: Exact-day dates: hits the fact extractor's tiebreaker
                gave no verdict on (``FactManager.learn``).
        """
        result = await self.facts.learn(
            input,
            session=session,
            encoded_frame=encoded_frame,
            encoded_censors=encoded_censors,
            exclude_ids=exclude_ids,
            precomputed_embedding=precomputed_embedding,
            **({"unjudged_ids": unjudged_ids} if unjudged_ids else {}),
        )

        # F023: Skip event emission for rejected facts (FactRejected has no .id)
        if isinstance(result, FactRejected):
            return result

        # F022 Phase 2: Emit on in-process EventBus for cross-type graph linking.
        # The DB audit event (via FactManager._emit_event) does NOT reach the bus.
        #
        # Codex r20 (F086) — exemplar isolation touchpoint 8. Exemplar writes are
        # SUPPRESSED here: the bounded (1000) EventBus cannot drain while the
        # episode_summarized handler is still running, and exemplar_max_per_episode
        # (5000) would flood it — most events dropped, and for each survivor the
        # sole subscriber (FactGraphLinker, active when cross_type_linking_enabled,
        # default true) enqueues a cross-type graph-link pass that mints
        # exemplar->decision/episode similarity edges. That is graph pollution for
        # an intentionally isolated corpus, so skipping emission is the intent, not
        # a side effect. The DB audit event above is retained (persistent, not
        # bus-bound, not consumed by the linker). Gate on input.source — the same
        # idiom as the other isolation touchpoints.
        if self._bus is not None and input.source != "exemplar_extractor":
            event = Event(
                type="fact_learned",
                agent_id=self.agent_id,
                data={
                    "fact_id": str(result.id),
                    "content": result.content,
                    "category": result.category,
                    "subject": result.subject,
                    "modifies": "memory",
                },
            )
            if session is None:
                # facts.learn owned the session and has committed.
                await self._bus.emit(event)
            else:
                # Caller-owned transaction: publish only once the CALLER
                # commits (the linker reads the row in its own session), and
                # publish nothing on rollback. Same as Brain.record.
                emit_after_commit(session, self._bus, event, self._pending_emits, key="nous_heart_pending_bus_events")

        return result

    async def confirm_fact(self, fact_id: UUID, session: AsyncSession | None = None) -> FactDetail:
        """Confirm a fact is still true."""
        return await self.facts.confirm(fact_id, session)

    async def supersede_fact(
        self,
        old_id: UUID,
        new_fact: FactInput,
        session: AsyncSession | None = None,
        *,
        reason: FactDeactivationReason = "superseded",
    ) -> FactDetail:
        """Replace a fact with a newer version. ``reason`` is recorded on the old row."""
        return await self.facts.supersede(old_id, new_fact, session, reason=reason)

    async def contradict_fact(
        self,
        fact_id: UUID,
        new_fact: FactInput,
        session: AsyncSession | None = None,
    ) -> FactDetail:
        """Store a fact that contradicts an existing one."""
        return await self.facts.contradict(fact_id, new_fact, session)

    async def get_fact(self, fact_id: UUID, session: AsyncSession | None = None) -> FactDetail:
        """Fetch a single fact. Raises ValueError if not found (P2-7)."""
        result = await self.facts.get(fact_id, session)
        if result is None:
            raise ValueError(f"Fact {fact_id} not found")
        return result

    async def search_facts(
        self,
        query: str,
        limit: int = 10,
        category: str | None = None,
        active_only: bool = True,
        exclude_categories: list[str] | None = None,
        session: AsyncSession | None = None,
        include_categories: list[str] | None = None,
        require_keyword_hit: bool = False,
        track_access: bool = True,
        keyword_text: str | None = None,
    ) -> list[FactSummary]:
        """Hybrid search over facts. ``keyword_text``, when set, is what the
        keyword leg matches instead of ``query`` (which is still embedded)."""
        return await self.facts.search(
            query,
            limit,
            category,
            active_only,
            exclude_categories,
            session,
            include_categories=include_categories,
            require_keyword_hit=require_keyword_hit,
            track_access=track_access,
            keyword_text=keyword_text,
        )

    async def find_similar_facts(
        self,
        content: str,
        limit: int = 5,
        session: AsyncSession | None = None,
        *,
        exclude_sources: Sequence[str] | None = None,
    ) -> list[FactSummary]:
        """Raw-cosine nearest-neighbor probe for write-path dedup (audit S1).

        Scores are raw cosine similarity in [0, 1] — thresholdable, unlike
        the rank-encoded RRF scores from search_facts. No access tracking.

        Codex r11 (F086): ``exclude_sources`` filters those source values from
        the candidate set — the Leg-1 dedup probes pass ``("exemplar_extractor",)``
        so a conversational fact is never swallowed into a backfilled exemplar
        row. NULL-source rows stay included.
        """
        return await self.facts.find_similar_for_dedup(content, limit, session, exclude_sources=exclude_sources)

    async def get_superseded_contents(
        self,
        fact_ids: list[UUID],
        session: AsyncSession | None = None,
    ) -> dict[UUID, list[str]]:
        """Contents of facts superseded by each given fact (lineage annotation)."""
        return await self.facts.get_superseded_contents(fact_ids, session)

    async def list_facts_by_category(
        self,
        categories: list[str],
        active_only: bool = True,
        limit: int = 20,
        session: AsyncSession | None = None,
        exclude_sources: list[str] | None = None,
        require_tag: str | None = None,
        learned_within_days: int | None = None,
    ) -> list[FactSummary]:
        """Load facts by category without semantic search (Tier 1)."""
        return await self.facts.list_by_category(
            categories,
            active_only,
            limit,
            session,
            exclude_sources,
            require_tag=require_tag,
            learned_within_days=learned_within_days,
        )

    async def get_current_fact(self, fact_id: UUID, session: AsyncSession | None = None) -> FactDetail:
        """Follow superseded_by chain to find current version."""
        return await self.facts.get_current(fact_id, session)

    async def list_facts(
        self,
        limit: int = 50,
        offset: int = 0,
        category: str | None = None,
        active_only: bool = True,
        confidence_min: float | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        sort: str = "created_at",
        order: str = "desc",
        session: AsyncSession | None = None,
    ) -> tuple[list[FactSummary], int]:
        """List facts with pagination and filters (F021 browse mode)."""
        return await self.facts.list_all(
            limit,
            offset,
            category,
            active_only,
            confidence_min,
            date_from,
            date_to,
            sort,
            order,
            session,
        )

    async def deactivate_fact(
        self,
        fact_id: UUID,
        session: AsyncSession | None = None,
        *,
        reason: FactDeactivationReason = "removed",
    ) -> None:
        """Soft-delete a fact. ``reason`` is recorded on the row."""
        await self.facts.deactivate(fact_id, session, reason=reason)

    async def set_fact_tag(self, fact_id: UUID, tag: str, present: bool, session: AsyncSession | None = None) -> None:
        """Add or remove a tag on a fact (curation surface for profile core)."""
        await self.facts.set_tag(fact_id, tag, present, session)

    async def link_facts(
        self,
        source_id: UUID,
        target_id: UUID,
        relation: str,
        weight: float = 1.0,
        session: AsyncSession | None = None,
    ) -> None:
        """Create an idempotent fact↔fact graph edge.

        Public wrapper over FactManager._create_graph_edge for callers outside
        the write path (e.g. the sleep-cycle F031 resolver) that need to persist
        a supersedes/contradicts edge. Idempotent (ON CONFLICT DO NOTHING) and
        savepoint-wrapped, so a re-run over the same pair is a no-op.
        """
        if session is None:
            async with self.db.session() as session:
                await self.facts._create_graph_edge(
                    source_id,
                    target_id,
                    "fact",
                    "fact",
                    relation,
                    weight,
                    session,
                )
                await session.commit()
            return
        await self.facts._create_graph_edge(
            source_id,
            target_id,
            "fact",
            "fact",
            relation,
            weight,
            session,
        )

    async def find_contradiction_candidates(
        self,
        limit: int = 10,
        session: AsyncSession | None = None,
    ) -> list[dict]:
        """F031: Find active fact pairs with same subject and high similarity."""
        return await self.facts.find_contradiction_candidates(limit=limit, session=session)

    # ==================================================================
    # Procedures
    # ==================================================================

    async def store_procedure(self, input: ProcedureInput, session: AsyncSession | None = None) -> ProcedureDetail:
        """Store a new procedure, or return the one it duplicates (F102, ProcedureManager.store)."""
        result = await self.procedures.store(input, session)

        # F040: Emit on in-process EventBus for procedure graph linking.
        # The DB audit event (via _emit_event) does NOT reach the bus.
        # Built from the stored row, not the input: a dedupe merge returns the row it merged into.
        await self._emit_procedure_relink(result)
        return result

    async def update_procedure_body(
        self,
        procedure_id: UUID,
        input: ProcedureInput,
        session: AsyncSession | None = None,
        *,
        expected_version: int | None = None,
        reason: str | None = None,
    ) -> ProcedureDetail:
        """Refresh a procedure's body in place, preserving learned stats (audit bug 9).

        A new version (F102), with ``reason`` kept on it; a stale ``expected_version``
        raises ProcedureConflictError.
        """
        result = await self.procedures.update_body(
            procedure_id, input, session, expected_version=expected_version, reason=reason
        )
        await self._emit_procedure_relink(result)
        return result

    async def restore_procedure_version(
        self,
        procedure_id: UUID,
        version: int,
        session: AsyncSession | None = None,
        *,
        expected_version: int | None = None,
    ) -> ProcedureDetail:
        """Bring back an earlier version's body as a new version (F102)."""
        result = await self.procedures.restore(procedure_id, version, session, expected_version=expected_version)
        await self._emit_procedure_relink(result)
        return result

    async def list_procedure_versions(
        self, procedure_id: UUID, session: AsyncSession | None = None
    ) -> list[ProcedureVersionDetail]:
        """Every recorded version of a procedure's body, oldest first (F102)."""
        return await self.procedures.list_versions(procedure_id, session)

    async def get_procedure_version(
        self, procedure_id: UUID, version: int, session: AsyncSession | None = None
    ) -> ProcedureVersionDetail | None:
        """One recorded version of a procedure's body, or None (F102)."""
        return await self.procedures.get_version(procedure_id, version, session)

    async def weak_learned_procedure_ids(
        self,
        *,
        weakness_threshold: float,
        stale_before: datetime,
        revise_reason_prefix: str,
        limit: int = 50,
    ) -> list[UUID]:
        """Auto-learned procedures due a weak review (see ProcedureManager.weak_learned_ids)."""
        return await self.procedures.weak_learned_ids(
            weakness_threshold=weakness_threshold,
            stale_before=stale_before,
            revise_reason_prefix=revise_reason_prefix,
            limit=limit,
        )

    async def _emit_procedure_relink(self, result: ProcedureDetail) -> None:
        """Emit procedure_stored for a stored or rewritten body, for graph linking (a job lesson gets no edges)."""
        if self._bus is not None and not is_job_lesson(result):
            await self._bus.emit(
                Event(
                    type="procedure_stored",
                    agent_id=self.agent_id,
                    data={
                        "procedure_id": str(result.id),
                        "name": result.name,
                        "domain": result.domain or "",
                        "description": result.description or "",
                        "tags": result.tags or [],
                    },
                )
            )

    async def append_procedure_notes(
        self,
        procedure_id: UUID,
        pick: Callable[[list[str]], list[str]],
        session: AsyncSession | None = None,
        *,
        expected_version: int | None = None,
    ) -> list[str]:
        """Append the notes ``pick`` chooses from the procedure's current ones; returns them.

        Its other fields and stats are kept. ``pick`` sees the notes under a row lock.
        Appended notes are a new version (F102); ``expected_version`` as for update_procedure_body.
        """
        return await self.procedures.append_notes(procedure_id, pick, session, expected_version=expected_version)

    async def activate_procedure(self, procedure_id: UUID, session: AsyncSession | None = None) -> ProcedureDetail:
        """Mark a procedure as activated."""
        return await self.procedures.activate(procedure_id, session)

    async def record_procedure_outcome(
        self,
        procedure_id: UUID,
        outcome: ProcedureOutcome,
        frame_type: str | None = None,
        session: AsyncSession | None = None,
        attribution: ProcedureAttribution | None = None,
    ) -> ProcedureDetail:
        """Record procedure activation outcome."""
        return await self.procedures.record_outcome(procedure_id, outcome, frame_type, session, attribution)

    async def get_procedure(self, procedure_id: UUID, session: AsyncSession | None = None) -> ProcedureDetail:
        """Fetch a single procedure. Raises ValueError if not found (P2-7)."""
        result = await self.procedures.get(procedure_id, session)
        if result is None:
            raise ValueError(f"Procedure {procedure_id} not found")
        return result

    async def search_procedures(
        self,
        query: str,
        limit: int = 10,
        domain: str | None = None,
        frame_type: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[ProcedureSummary]:
        """Hybrid search over procedures."""
        return await self.procedures.search(query, limit, domain, frame_type, session)

    async def find_similar_procedures(
        self,
        query: str,
        limit: int = 10,
        session: AsyncSession | None = None,
        *,
        cards_only: bool = False,
    ) -> list[ProcedureSummary]:
        """Raw-cosine probe for §14 selection — scores are cosine, not RRF
        rank, so a relevance floor can be meaningfully applied (codex P2).
        How-to procedures by default; ``cards_only`` probes strategy cards."""
        return await self.procedures.find_similar_for_selection(query, limit, session, cards_only=cards_only)

    async def procedure_similarities(
        self,
        query: str,
        ids: list[UUID],
        session: AsyncSession | None = None,
    ) -> dict[UUID, float]:
        """Cosine of each given procedure to ``query``: the probe's cosine, for given rows."""
        return await self.procedures.similarities(query, ids, session)

    async def list_procedures(
        self,
        limit: int = 50,
        offset: int = 0,
        domain: str | None = None,
        active_only: bool = True,
        min_activations: int | None = None,
        session: AsyncSession | None = None,
        *,
        include_strategy_cards: bool = False,
        include_job_lessons: bool = False,
    ) -> tuple[list[ProcedureSummary], int]:
        """List procedures with pagination and filters (F021).

        How-to procedures only, unless ``include_strategy_cards`` / ``include_job_lessons``.
        """
        return await self.procedures.list_all(
            limit,
            offset,
            domain,
            active_only,
            min_activations,
            session,
            include_strategy_cards=include_strategy_cards,
            include_job_lessons=include_job_lessons,
        )

    async def retire_procedure(
        self, procedure_id: UUID, session: AsyncSession | None = None, *, reason: dict | None = None
    ) -> None:
        """Retire a procedure; a ``reason`` is kept as its ``runtime_metadata["retired"]``."""
        await self.procedures.retire(procedure_id, session, reason=reason)

    async def list_job_lessons(
        self,
        schedule_id: str | None = None,
        *,
        active: bool | None = True,
        limit: int | None = None,
        session: AsyncSession | None = None,
    ) -> list[JobLesson]:
        """This agent's job lessons, newest first: one job's with ``schedule_id``; active ones by default.

        ``limit`` keeps the newest N.
        """
        return await self.procedures.list_job_lessons(schedule_id, active=active, limit=limit, session=session)

    async def find_similar_job_lessons(
        self,
        query: str,
        schedule_id: str,
        limit: int = 3,
        session: AsyncSession | None = None,
    ) -> list[ProcedureSummary]:
        """Raw-cosine nearest active job lessons of one job to ``query`` ([] without embeddings)."""
        return await self.procedures.find_similar_job_lessons(query, schedule_id, limit, session)

    async def get_procedure_by_name(self, name: str, session: AsyncSession | None = None) -> ProcedureDetail | None:
        """Fetch the active how-to procedure with this name (never a strategy card)."""
        return await self.procedures.get_by_name(name, session)

    async def is_procedure_name_superseded(self, name: str, session: AsyncSession | None = None) -> bool:
        """True if a consolidated (archived) procedure with this name exists (dedup Phase 0)."""
        return await self.procedures.is_name_superseded(name, session)

    async def reactivate_procedure(self, procedure_id: UUID, session: AsyncSession | None = None) -> None:
        """Reactivate an inactive procedure."""
        await self.procedures.reactivate(procedure_id, session)

    async def list_inactive_skill_procedures(self, session: AsyncSession | None = None) -> list[ProcedureDetail]:
        """List inactive skill procedures."""
        return await self.procedures.list_inactive_skills(session)

    async def reembed_procedures(self, session: AsyncSession | None = None) -> int:
        """Recompute embeddings for all active procedures (issue #197 backfill)."""
        return await self.procedures.reembed_all(session=session)

    async def get_evolution_candidates(self, session: AsyncSession | None = None) -> list:
        """Return procedures flagged for rewrite, retirement, investigation, or star status (F037)."""
        return await self.procedures.get_evolution_candidates(session)

    # ==================================================================
    # Censors
    # ==================================================================

    async def add_censor(self, input: CensorInput, session: AsyncSession | None = None) -> CensorDetail:
        """Create a new censor."""
        return await self.censors.add(input, session)

    async def check_censors(
        self,
        text: str,
        domain: str | None = None,
        session: AsyncSession | None = None,
        *,
        stops_only: bool = False,
    ) -> list[CensorMatch]:
        """Check text against active censors (with side effects)."""
        return await self.censors.check(text, domain, session, stops_only=stops_only)

    async def escalate_censor(self, censor_id: UUID, session: AsyncSession | None = None) -> CensorDetail:
        """Manually escalate censor severity."""
        return await self.censors.escalate(censor_id, session)

    async def list_censors(
        self,
        domain: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[CensorDetail]:
        """List all active censors."""
        return await self.censors.list_active(domain, session)

    async def list_censors_paginated(
        self,
        limit: int = 50,
        offset: int = 0,
        action: str | None = None,
        active_only: bool = True,
        domain: str | None = None,
        session: AsyncSession | None = None,
    ) -> tuple[list[CensorDetail], int]:
        """List censors with pagination and filters (F021)."""
        return await self.censors.list_all(limit, offset, action, active_only, domain, session)

    async def deactivate_censor(self, censor_id: UUID, session: AsyncSession | None = None) -> None:
        """Deactivate a censor."""
        await self.censors.deactivate(censor_id, session)

    async def update_censor(
        self,
        censor_id: UUID,
        session: AsyncSession | None = None,
        **kwargs,
    ) -> CensorDetail:
        """Update specific fields on an existing censor (F031).

        Pass only the fields you want to change:
            trigger_action, action_instruction, unblock_pattern, reason, domain
        Pass None to clear a field.
        """
        return await self.censors.update(censor_id, session=session, **kwargs)

    # ==================================================================
    # Working Memory
    # ==================================================================

    async def get_or_create_working_memory(
        self, session_id: str, session: AsyncSession | None = None
    ) -> WorkingMemoryState:
        """Get or create working memory for a session."""
        return await self.working_memory.get_or_create(session_id, session)

    async def focus(
        self,
        session_id: str,
        task: str,
        frame: str | None = None,
        session: AsyncSession | None = None,
    ) -> WorkingMemoryState:
        """Set the current task and frame."""
        return await self.working_memory.focus(session_id, task, frame, session)

    async def load_to_working_memory(
        self,
        session_id: str,
        item: WorkingMemoryItem,
        session: AsyncSession | None = None,
    ) -> WorkingMemoryState:
        """Add an item to working memory."""
        return await self.working_memory.load_item(session_id, item, session)

    async def evict_from_working_memory(
        self,
        session_id: str,
        ref_id: UUID | None = None,
        session: AsyncSession | None = None,
    ) -> WorkingMemoryState:
        """Evict an item from working memory."""
        return await self.working_memory.evict(session_id, ref_id, session)

    async def get_working_memory(
        self, session_id: str, session: AsyncSession | None = None
    ) -> WorkingMemoryState | None:
        """Get current working memory state."""
        return await self.working_memory.get(session_id, session)

    async def clear_working_memory(self, session_id: str, session: AsyncSession | None = None) -> None:
        """Clear working memory for session."""
        await self.working_memory.clear(session_id, session)

    async def add_thread(
        self, session_id: str, thread: OpenThread, session: AsyncSession | None = None
    ) -> WorkingMemoryState:
        """Add an open thread to working memory."""
        return await self.working_memory.add_thread(session_id, thread, session)

    async def resolve_thread(
        self, session_id: str, description: str, session: AsyncSession | None = None
    ) -> WorkingMemoryState:
        """Resolve (remove) an open thread by description match."""
        return await self.working_memory.resolve_thread(session_id, description, session)

    # ==================================================================
    # Conversation State
    # ==================================================================

    async def save_conversation_state(
        self,
        agent_id: str,
        session_id: str,
        summary: str | None,
        messages: list[dict] | None,
        turn_count: int,
        compaction_count: int,
        session: AsyncSession | None = None,
    ) -> None:
        """Upsert conversation state for a session."""
        if session is None:
            async with self.db.session() as session:
                await self._save_conversation_state(
                    agent_id, session_id, summary, messages, turn_count, compaction_count, session
                )
                await session.commit()
                return
        await self._save_conversation_state(
            agent_id, session_id, summary, messages, turn_count, compaction_count, session
        )

    async def _save_conversation_state(
        self,
        agent_id: str,
        session_id: str,
        summary: str | None,
        messages: list[dict] | None,
        turn_count: int,
        compaction_count: int,
        session: AsyncSession,
    ) -> None:
        stmt = (
            pg_insert(ConversationState)
            .values(
                agent_id=agent_id,
                session_id=session_id,
                summary=summary,
                messages=messages,
                turn_count=turn_count,
                compaction_count=compaction_count,
            )
            .on_conflict_do_update(
                index_elements=["agent_id", "session_id"],
                set_={
                    "summary": summary,
                    "messages": messages,
                    "turn_count": turn_count,
                    "compaction_count": compaction_count,
                },
            )
        )
        await session.execute(stmt)
        await session.flush()

    async def load_conversation_state(
        self,
        agent_id: str,
        session_id: str,
        session: AsyncSession | None = None,
    ) -> dict | None:
        """Load conversation state for a session. Returns dict or None."""
        if session is None:
            async with self.db.session() as session:
                return await self._load_conversation_state(agent_id, session_id, session)
        return await self._load_conversation_state(agent_id, session_id, session)

    async def _load_conversation_state(
        self,
        agent_id: str,
        session_id: str,
        session: AsyncSession,
    ) -> dict | None:
        result = await session.execute(
            select(ConversationState)
            .where(ConversationState.agent_id == agent_id)
            .where(ConversationState.session_id == session_id)
        )
        row = result.scalars().first()
        if row is None:
            return None
        return {
            "id": str(row.id),
            "agent_id": row.agent_id,
            "session_id": row.session_id,
            "summary": row.summary,
            "messages": row.messages,
            "turn_count": row.turn_count,
            "compaction_count": row.compaction_count,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }

    async def delete_conversation_state(
        self,
        agent_id: str,
        session_id: str,
        session: AsyncSession | None = None,
    ) -> None:
        """Hard delete conversation state for a session."""
        if session is None:
            async with self.db.session() as session:
                await self._delete_conversation_state(agent_id, session_id, session)
                await session.commit()
                return
        await self._delete_conversation_state(agent_id, session_id, session)

    async def _delete_conversation_state(
        self,
        agent_id: str,
        session_id: str,
        session: AsyncSession,
    ) -> None:
        result = await session.execute(
            select(ConversationState)
            .where(ConversationState.agent_id == agent_id)
            .where(ConversationState.session_id == session_id)
        )
        row = result.scalars().first()
        if row is not None:
            await session.delete(row)
            await session.flush()

    # ==================================================================
    # Unified Recall (P2-3: Reciprocal Rank Fusion)
    # ==================================================================

    async def recall(
        self,
        query: str,
        limit: int = 10,
        types: list[str] | None = None,
        session: AsyncSession | None = None,
        residual_activations: dict[UUID, float] | None = None,
        apply_mmr: bool | None = None,
        date_window: DateWindow | None = None,
        stage_errors: dict[str, int] | None = None,
        dropped_out: list | None = None,
        stage_error_msgs: dict[str, str] | None = None,
    ) -> list[RecallResult]:
        """Search across ALL memory types, return ranked results.

        ``dropped_out`` is an optional caller-supplied list. When provided, the
        RecallResults cut by the final ``[:limit]`` are appended to it. That cut
        is the single largest drop on this path — per-type fetch is ``limit*2``
        across up to four types, so most of what is retrieved dies here. Without
        it a caller sees only survivors and cannot tell a thin corpus from a
        crowded one (F091).

        Each type's score comes from that type's own fusion, and the
        cross-type ranking sorts those scores as they are. Episodes, facts
        and procedures carry RRF scores normalised to [0, 1]: rank-derived
        within the type (vector/keyword merge, plus the cross-variant merge
        under query expansion), so 1.0 means "first in every list of this
        type", not an absolute relevance. Facts can carry one more list when
        a date window is given (the F075 date leg, stacked as a second merge
        or, with ``date_leg_inline_rrf``, inside the per-type merge), and no
        other type has that list. Censors carry raw cosine similarity, on a
        different scale. The scores share a range, not a meaning.

        F055: ``residual_activations`` is an optional ``{node_id: activation}``
        dict computed by ``ResidualActivator.compute_activations`` in the
        recall_deep tool layer. When provided + non-empty, ``_recall``
        applies an additive boost before CE rerank (spec §B). None or
        empty dict skips the boost (cold recall).

        F030.2: ``apply_mmr`` overrides the global MMR gate.
          - ``None`` — settings-driven (current default): MMR runs only when
            ``mmr_enabled`` is true AND CE didn't reorder (or
            ``mmr_skip_after_ce`` is false).
          - ``True`` — force MMR on regardless of ``mmr_enabled`` AND
            bypass ``mmr_skip_after_ce``. For diversity-hungry consumers
            (context packing) where coverage beats top-1 ranking.
          - ``False`` — force MMR off. For pure relevance scoring.

        ``stage_errors`` is an optional caller-supplied counter dict. When
        provided, a failed per-type sub-search increments
        ``stage_errors["heart_recall_<type>"]`` so the caller can tell
        "this leg found nothing" apart from "this leg crashed" — previously
        the failure was logged and dropped, leaving the return value
        indistinguishable between the two. Mirrors the accumulator pattern
        in ``retrieval_pipeline`` (``acc.stage_errors`` →
        ``PipelineStats.n_stage_errors``). Fail-open behaviour is unchanged:
        recall still returns whatever the surviving legs produced. The same
        dict also counts degraded legs: ``query_expansion`` (the expander
        raised), ``query_expansion_embed_fallback`` and ``<type>_embed_fallback``
        (the query embedding failed, so that search ran keyword-only).
        ``stage_error_msgs``, when given, keeps each key's first error text.
        """
        if session is None:
            async with self.db.session() as session:
                return await self._recall(
                    query,
                    limit,
                    types,
                    session,
                    residual_activations,
                    owns_session=True,
                    apply_mmr=apply_mmr,
                    date_window=date_window,
                    stage_errors=stage_errors,
                    dropped_out=dropped_out,
                    stage_error_msgs=stage_error_msgs,
                )
        # Caller-provided session: we never roll the whole session back (that
        # would discard uncommitted caller work earlier in the same
        # transaction). Each sub-search runs in its own SAVEPOINT instead, so a
        # failed one rolls back only itself (see _recall).
        return await self._recall(
            query,
            limit,
            types,
            session,
            residual_activations,
            owns_session=False,
            apply_mmr=apply_mmr,
            date_window=date_window,
            stage_errors=stage_errors,
            dropped_out=dropped_out,
            stage_error_msgs=stage_error_msgs,
        )

    def set_residual_activator(self, activator: ResidualActivator | None) -> None:
        """F055: Wire a ResidualActivator instance.

        Mirrors set_query_expander pattern. Called from main.py after
        Heart is built. Test fixtures may skip this; _recall handles
        ``self._residual_activator is None`` as a no-op.
        """
        if self._residual_activator is not None and activator is not None:
            logger.debug(
                "F055: set_residual_activator called twice; replacing %r with %r",
                type(self._residual_activator).__name__,
                type(activator).__name__,
            )
        self._residual_activator = activator

    def set_query_expander(self, expander: QueryExpander | None) -> None:
        """F050: Wire a QueryExpander instance for multi-query recall.

        Mirrors FactManager.set_llm_client at facts.py:141. Called from
        main.py after api_client.start(); test fixtures may skip this.

        Surfaces a DEBUG log on overwrite (silent-failure-hunter WARN #15)
        so accidental double-wiring during dev/test boot becomes visible
        without raising — set_query_expander is intentionally idempotent.
        """
        if self._query_expander is not None and expander is not None:
            logger.debug(
                "F050: set_query_expander called twice; replacing %r with %r",
                type(self._query_expander).__name__,
                type(expander).__name__,
            )
        self._query_expander = expander

    async def _recall(
        self,
        query: str,
        limit: int,
        types: list[str] | None,
        session: AsyncSession,
        residual_activations: dict[UUID, float] | None = None,
        owns_session: bool = True,
        apply_mmr: bool | None = None,
        date_window: DateWindow | None = None,
        stage_errors: dict[str, int] | None = None,
        dropped_out: list | None = None,
        stage_error_msgs: dict[str, str] | None = None,
    ) -> list[RecallResult]:
        search_types = types or ["episode", "fact", "procedure", "censor"]
        fetch_limit = limit * 2  # Fetch more for merging
        # fetch_limit is a ROW COUNT, but it also lands in _rrf_merge's
        # `limit`, which sets penalty_rank = limit + 1. Since `limit` here
        # comes from recall_deep (LLM-controlled, 1..50), the penalty base
        # swings 3..101 and rescores every single-leg result. Pin it when the
        # operator has configured a base. None = today's coupled behaviour.
        heart_penalty_limit = getattr(
            self.settings,
            "heart_rrf_penalty_limit",
            None,
        )
        # C-4: the original query's share of the cross-variant fusion. Read
        # here, from this Heart's Settings, so an eval's model_copy reaches it.
        original_weighted = bool(getattr(self.settings, "query_expansion_original_weighted", False))

        # Execute searches sequentially — AsyncSession is not safe for
        # concurrent use, so asyncio.gather would risk InvalidRequestError.
        search_map: dict[str, object] = {}
        if "episode" in search_types:
            search_map["episode"] = ("episodes", {"limit": fetch_limit})
        if "fact" in search_types:
            search_map["fact"] = ("facts", {"limit": fetch_limit})
        if "procedure" in search_types:
            search_map["procedure"] = ("procedures", {"limit": fetch_limit})
        if "censor" in search_types:
            search_map["censor"] = ("censors", {"limit": fetch_limit})

        if not search_map:
            return []

        # F050: Optionally expand the query into variants via Haiku, then embed
        # them in a single batch call. variant_pairs stays None on any failure
        # so sub-managers fall back to the existing single-query path
        # (byte-identical when variant_pairs is None — see plan v2 §invariant).
        variant_pairs: list[tuple[str, list[float] | None]] | None = None
        if self.settings.query_expansion_enabled and self._query_expander is not None and self._embeddings:
            try:
                variants = await self._query_expander.expand(query, self.agent_id)
            except Exception as exc:
                # Defensive — expand() should never raise per spec, but belt & braces.
                # expand() fails open on its own LLM errors, so this counts only
                # what escapes it; those are logged inside query_expansion.
                logger.warning("F050: query_expander.expand raised, using [query]: %s", exc)
                note_stage_error(stage_errors, stage_error_msgs, "query_expansion", exc)
                variants = [query]

            if len(variants) > 1:
                try:
                    # A read path: during an outage, fall back at once (below).
                    embeddings = await embed_query(self._embeddings, variants, batch=True, fail_fast=True)
                    variant_pairs = list(zip(variants, embeddings))
                except Exception as exc:
                    logger.warning(
                        "F050: embed_batch failed for %d variants, falling back to single-query: %s",
                        len(variants),
                        exc,
                    )
                    note_stage_error(stage_errors, stage_error_msgs, "query_expansion_embed_fallback", exc)
                    variant_pairs = None

        keys: list[str] = []
        results_list: list[object] = []
        for memory_type, (_mgr_name, _kw) in search_map.items():
            try:
                # Caller-owned session: each sub-search runs in a SAVEPOINT, so a
                # SQL error rolls back only that sub-search. Without it the error
                # aborted the caller's transaction, every later sub-search failed
                # with "current transaction is aborted", and recall read as "no
                # results". An owned session is rolled back in the except below.
                savepoint = contextlib.nullcontext() if owns_session else session.begin_nested()
                async with savepoint:
                    if memory_type == "episode":
                        result = await self.episodes.search(
                            query,
                            fetch_limit,
                            session,
                            variant_pairs=variant_pairs,
                            penalty_limit=heart_penalty_limit,
                            original_weighted=original_weighted,
                            stage_errors=stage_errors,
                            stage_error_msgs=stage_error_msgs,
                        )
                    elif memory_type == "fact":
                        # This fetches twice what survives the cut below
                        # (fetch_limit), so access is tracked for the survivors
                        # there, not here.
                        result = await self.facts.search(
                            query,
                            fetch_limit,
                            session=session,
                            variant_pairs=variant_pairs,
                            date_window=date_window,
                            penalty_limit=heart_penalty_limit,
                            original_weighted=original_weighted,
                            track_access=False,
                            stage_errors=stage_errors,
                            stage_error_msgs=stage_error_msgs,
                        )
                    elif memory_type == "procedure":
                        result = await self.procedures.search(
                            query,
                            fetch_limit,
                            session=session,
                            variant_pairs=variant_pairs,
                            penalty_limit=heart_penalty_limit,
                            original_weighted=original_weighted,
                            stage_errors=stage_errors,
                            stage_error_msgs=stage_error_msgs,
                        )
                    else:
                        # P1-5: Use read-only search, not check.
                        # censors use cosine similarity, not hybrid_search — variants do not apply.
                        result = await self.censors.search(query, fetch_limit, session=session)
                keys.append(memory_type)
                results_list.append(result)
            except Exception as exc:
                keys.append(memory_type)
                results_list.append(exc)
                # The AsyncSession may be in a failed-transaction state
                # (e.g., asyncpg InFailedSQLTransactionError after a SQL-level
                # error like UndefinedColumnError). Rolling back clears the
                # failed state so subsequent sub-searches in this loop don't
                # cascade-fail with "current transaction is aborted".
                #
                # Only rollback when we own the session — otherwise we'd
                # silently discard uncommitted caller work in the same
                # transaction. A caller-provided session was recovered by the
                # SAVEPOINT above, which rolled back just this sub-search.
                if owns_session:
                    try:
                        await session.rollback()
                    except Exception:
                        logger.warning(
                            "Recall sub-search rollback failed for %s; remaining sub-searches will likely fail",
                            memory_type,
                            exc_info=True,
                        )

        # Each type keeps the score its own search produced: per-type RRF
        # scores in [0, 1] for episodes, facts and procedures, raw cosine for
        # censors. The sort below compares them as they are (see recall()).
        merged: list[RecallResult] = []

        for memory_type, raw_results in zip(keys, results_list):
            if isinstance(raw_results, Exception):
                logger.warning(
                    "Recall sub-search failed for %s: %s",
                    memory_type,
                    raw_results,
                )
                # Report the failure to the caller. Without this, a crashed
                # leg is indistinguishable from an empty one in the return
                # value — a store two migrations behind raises
                # UndefinedColumnError on the fact leg and recall still
                # returns plausible episode/chunk results with no signal.
                note_stage_error(stage_errors, stage_error_msgs, f"heart_recall_{memory_type}", raw_results)
                continue

            for item in raw_results:
                raw = getattr(item, "score", None)
                original_score = raw if raw is not None else 0.0
                recall_result = self._to_recall_result(memory_type, item, original_score)
                if recall_result is not None:
                    merged.append(recall_result)

        # F055: post-fusion residual-activation boost. Position is AFTER
        # RRF/graph merge but BEFORE F042 CE rerank (spec §B) — biases CE's
        # head-cut selection rather than overriding CE's sigmoid-normalized
        # output. None or empty activations dict → no-op.
        if residual_activations and self._residual_activator is not None:
            try:
                merged = self._residual_activator.boost_scores(merged, residual_activations)
            except Exception:
                logger.warning("F055: boost_scores raised, continuing without boost", exc_info=True)

        # F042: Cross-encoder reranking (between RRF merge and MMR).
        # Sort by hybrid score globally first so the head slice for CE is
        # selected by relevance, not by per-type append order (which would
        # otherwise let later memory types be excluded from reranking even
        # when their scores are higher than earlier types').
        ce_enabled = RuntimeConfig.get().get_cross_encoder_enabled(self.settings)
        # cross_encoder_order_only: the CE does not rerank here, before the cut,
        # so the MMR gate and the selection below run exactly as with the CE
        # off; it reorders only the selected set, after the cut (further down).
        ce_order_only = ce_enabled and getattr(self.settings, "cross_encoder_order_only", False) is True
        # F030.1: Track whether CE actually reordered the head; the MMR gate
        # below uses this to skip diversity re-ranking when CE has already
        # produced a relevance-ordered head. Default False so that CE-disabled
        # / CE-failed paths still get MMR's cold-path diversity.
        ce_reordered = False
        if ce_enabled and not ce_order_only and len(merged) > 1 and CROSS_ENCODER_AVAILABLE:
            merged.sort(key=lambda r: r.score, reverse=True)
            try:
                pre_ce_head = [r.id for r in merged[: self.settings.cross_encoder_max_candidates]]
                merged = await cross_encoder_rerank(
                    query=query,
                    candidates=merged,
                    text_fn=lambda r: r.summary or "",
                    model_name=self.settings.cross_encoder_model,
                    max_candidates=self.settings.cross_encoder_max_candidates,
                    text_limit=self.settings.cross_encoder_text_limit,
                )
                post_ce_head = [r.id for r in merged[: self.settings.cross_encoder_max_candidates]]
                ce_reordered = pre_ce_head != post_ce_head
                logger.info(
                    "Cross-encoder: reranked %d candidates (head=%d), reordered=%s",
                    len(merged),
                    len(pre_ce_head),
                    ce_reordered,
                )
            except Exception as exc:
                logger.warning("Cross-encoder rerank failed, keeping RRF order: %s", exc)

        # F030: MMR diversity re-ranking.
        # F030.1: Skip MMR when CE just reordered the head — the F051 harness
        # measured a +30% MRR uplift (and +190% on jargon-drift) by gating
        # MMR off in this case. MMR's diversity selection over CE's reordered
        # top-20 otherwise neutralizes CE's relevance signal. Set
        # NOUS_MMR_SKIP_AFTER_CE=false to restore pre-F030.1 chained behavior.
        # F030.2: per-consumer override — `apply_mmr=True` from the caller
        # forces MMR on regardless of `mmr_enabled` AND bypasses the
        # skip-after-CE gate. `apply_mmr=False` forces MMR off. None keeps
        # the settings-driven default. Diversity-hungry callers (context
        # packing) opt in; ranking-sensitive callers leave it None.
        if apply_mmr is True:
            mmr_blocked_by_ce = False
            mmr_active = True
            logger.info("MMR: forced on (F030.2 apply_mmr=True override)")
        elif apply_mmr is False:
            mmr_blocked_by_ce = False
            mmr_active = False
            logger.info("MMR: forced off (F030.2 apply_mmr=False override)")
        else:
            mmr_blocked_by_ce = ce_reordered and self.settings.mmr_skip_after_ce
            mmr_active = self.settings.mmr_enabled and not mmr_blocked_by_ce
            if mmr_blocked_by_ce:
                logger.info("MMR: skipped (F030.1 — CE reordered head, mmr_skip_after_ce=True)")
        # F091: snapshot before the ranking block, which cuts to `limit` in
        # three different places (mmr_rerank's own limit, the MMR-failure
        # fallback, and the plain sort branch). Diffing once at the return
        # covers all three without instrumenting each.
        _pre_cut = list(merged) if dropped_out is not None else None

        if mmr_active and len(merged) > 1 and self._embeddings:
            try:
                # Group IDs by type for batch fetch
                type_ids: dict[str, list[UUID]] = {}
                for r in merged:
                    type_ids.setdefault(r.type, []).append(r.id)

                # Batch-fetch embeddings for candidates
                embeddings = await batch_fetch_embeddings(session, type_ids, self.agent_id)
                logger.info(
                    "MMR: fetched %d/%d embeddings for reranking (λ=%.2f)",
                    len(embeddings),
                    len(merged),
                    self.settings.mmr_diversity_weight,
                )

                # Generate query embedding for MMR relevance term
                query_embedding = await embed_query(self._embeddings, query, fail_fast=True)
                # The model may have switched after fetching the candidates.
                await vector_slot(session, self.agent_id, query_embedding, *embeddings.values())

                pre_mmr_order = [r.id for r in merged[:limit]]
                merged = mmr_rerank(
                    candidates=merged,
                    embeddings=embeddings,
                    query_embedding=query_embedding,
                    lambda_=self.settings.mmr_diversity_weight,
                    limit=limit,
                )
                post_mmr_order = [r.id for r in merged]
                reordered = pre_mmr_order != post_mmr_order
                types_in_result = set(r.type for r in merged)
                logger.info(
                    "MMR: selected %d results across %d types, reordered=%s",
                    len(merged),
                    len(types_in_result),
                    reordered,
                )
            except Exception as exc:
                logger.warning("MMR reranking failed, falling back to score sort: %s", exc)
                merged.sort(key=lambda r: r.score, reverse=True)
                merged = merged[:limit]
        else:
            # Sort by original hybrid score DESC
            merged.sort(key=lambda r: r.score, reverse=True)
            merged = merged[:limit]

        if _pre_cut is not None:
            _kept = {(r.id, r.type) for r in merged}
            dropped_out.extend(r for r in _pre_cut if (r.id, r.type) not in _kept)

        # cross_encoder_order_only: the set above is the CE-off selection; the
        # CE reorders only it. Each reranked row carries its CE sigmoid, the
        # same per-(query, text) score the pre-cut rerank gives it, and the
        # list is sorted by score as the CE path's sort above does, so every
        # consumer of Heart's scores and order sees the CE's, within this set.
        # A lone selected row is scored too, as the pre-cut rerank scores it.
        if ce_order_only and merged and CROSS_ENCODER_AVAILABLE:
            try:
                pre_ce_order = [r.id for r in merged]
                reranked = await cross_encoder_rerank(
                    query=query,
                    candidates=merged,
                    text_fn=lambda r: r.summary or "",
                    model_name=self.settings.cross_encoder_model,
                    max_candidates=self.settings.cross_encoder_max_candidates,
                    text_limit=self.settings.cross_encoder_text_limit,
                )
                # The reranker hands back the same list when it scored nothing
                # (load or predict failure): keep the selection order, MMR's
                # included, rather than re-sort it by the selection scores.
                if reranked is not merged:
                    merged = reranked
                    # Rows past the reranked head keep their selection score, on another scale than the
                    # sigmoid: cap each at the lowest scored head row so none outranks a reranked row.
                    head_n = self.settings.cross_encoder_max_candidates
                    floor = min(r.score for r in merged[:head_n] if r.score != float("-inf"))
                    for r in merged[head_n:]:
                        r.score = min(r.score, floor)
                    merged.sort(key=lambda r: r.score, reverse=True)
                logger.info(
                    "Cross-encoder (order only): reordered the %d selected, reordered=%s",
                    len(merged),
                    pre_ce_order != [r.id for r in merged],
                )
            except Exception as exc:
                logger.warning("Cross-encoder order-only rerank failed, keeping the selection order: %s", exc)

        # F027 access tracking for the facts this recall returns.
        returned_fact_ids = [r.id for r in merged if r.type == "fact"]
        if returned_fact_ids:
            self.facts._fire_track_access(returned_fact_ids)

        # F079 catalog-first: recall_deep returns procedures as name+desc summaries (like
        # facts/episodes). Procedure BREADTH is the static `## Procedure Catalog` and DEPTH
        # is get_procedure(<name>) on selection — recall_deep no longer inlines bodies.
        return merged

    def _to_recall_result(self, memory_type: str, item: object, score: float) -> RecallResult | None:
        """Convert a typed search result to a RecallResult."""
        if isinstance(item, EpisodeSummary):
            return RecallResult(
                type="episode",
                id=item.id,
                summary=item.summary,
                score=score,
                metadata={
                    "title": item.title,
                    "outcome": item.outcome,
                    "started_at": item.started_at.isoformat() if item.started_at else None,
                },
            )
        elif isinstance(item, FactSummary):
            return RecallResult(
                type="fact",
                id=item.id,
                summary=item.content,
                score=score,
                metadata={
                    "category": item.category,
                    "subject": item.subject,
                    "confidence": item.confidence,
                    # F075: surface event_date so Layer 3 boost (in
                    # _heart_results_to_pipeline) + downstream consumers
                    # see the iso string. None for stable facts.
                    "event_date": item.event_date.isoformat() if item.event_date else None,
                    # When the fact was stated; the recall_deep recency
                    # resolver orders conflicting facts by it.
                    "learned_at": item.learned_at.isoformat() if item.learned_at else None,
                    # The remaining persisted FactSummary fields. Carried so a
                    # consumer holding a fact-derived result can read the fact's
                    # REAL values instead of a default standing in for them —
                    # `run_python`'s recall_deep returns these to scripts, and a
                    # script filtering on `active` or `actionable` against a
                    # fabricated None silently decides from data that was never
                    # true. Purely additive: every metadata consumer reads
                    # specific keys via `.get`, nothing iterates or renders the
                    # dict, so recall_deep's text output is unchanged.
                    # `recency_status`/`recency_date` are deliberately NOT seeded
                    # here — they are transient verdicts the recency resolver
                    # writes downstream, and absent genuinely means "no verdict".
                    "active": item.active,
                    "tags": list(item.tags or []),
                    "superseded_by": item.superseded_by,
                    "actionable": item.actionable,
                    "actionable_confidence": item.actionable_confidence,
                    "overrides_prior": item.overrides_prior,
                    # 097: event time and statement time, as iso strings like
                    # event_date. Carried for scripts; nothing renders them yet.
                    "valid_from": item.valid_from.isoformat() if item.valid_from else None,
                    "valid_to": item.valid_to.isoformat() if item.valid_to else None,
                    "mentioned_at": item.mentioned_at.isoformat() if item.mentioned_at else None,
                    # K-13: who wrote the fact. recall_deep marks an inferred or
                    # merged fact from it when fact_source_marker_enabled is on.
                    "source": item.source,
                },
            )
        elif isinstance(item, ProcedureSummary):
            # name+desc summary only; the full body is loaded on demand via
            # get_procedure(<name>) (F079 catalog-first depth path).
            return RecallResult(
                type="procedure",
                id=item.id,
                summary=f"{item.name}: {item.description}" if item.description else item.name,
                score=score,
                metadata={
                    "domain": item.domain,
                    "effectiveness": item.effectiveness,
                    "activation_count": item.activation_count,
                },
            )
        elif isinstance(item, CensorMatch):
            return RecallResult(
                type="censor",
                id=item.id,
                summary=f"{item.trigger_pattern}: {item.reason}",
                score=score,
                metadata={
                    "action": item.action,
                    "domain": item.domain,
                    # Which leg found it, so a printed score names its scale.
                    "matched_by": item.matched_by,
                },
            )
        return None
