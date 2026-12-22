"""Fact Extractor — proactively learns facts from episode summaries.

Listens to: episode_summarized
Uses the structured summary to identify facts worth remembering.
Deduplicates against existing facts before storing.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select


def _parse_episode_uuid(episode_id: str | None) -> UUID | None:
    """Convert a fact_extractor episode_id to UUID, returning None on garbage.

    The handle() event path falls back to ``"?"`` when the upstream event
    data is missing ``episode_id``; previous bug (orphan-rate audit
    2026-04-30) was that FactInput.source_episode_id was never set, so
    every extracted fact had a NULL FK and ``link_episode_deterministic``
    produced zero edges.
    """
    if not episode_id or episode_id == "?":
        return None
    try:
        return UUID(episode_id)
    except (ValueError, TypeError):
        return None

from nous.api.execution_context import is_background_session
from nous.brain.graph_linker import GraphLinker
from nous.cognitive.context import TIER1_FACT_CATEGORIES
from nous.config import Settings
from nous.events import Event, EventBus
from nous.handlers import (
    LLMClient,
    call_background_llm,
    cap_candidate_facts,
    log_outside_content_shadow,
    parse_llm_json,
)
from nous.handlers.exemplar_ingest import ingest_exemplars
from nous.heart.category_prompts import TIER1_CATEGORY_GUIDANCE
from nous.heart.exemplars import is_exemplar_stream
from nous.heart.facts import _VISIT_VERB, _claim_tokens, _home_of
from nous.heart.heart import Heart
from nous.heart.schemas import OUTSIDE_REPORT_SOURCE, FactDetail, FactInput, FactRejected, date_was_dropped
from nous.heart.temporal import (
    HasInterval,
    Interval,
    as_date,
    claim_marks,
    compare_assertions,
    exact_day_dates_on,
    interval_relation,
    is_span,
    name_different_periods,
)
from nous.storage.models import Fact

logger = logging.getLogger(__name__)

_EXTRACT_PROMPT = """Review the following conversation summary and extract facts worth remembering long-term.

Focus on:
- User preferences (tools, formats, units, communication style)
- Project/system facts (architecture, constraints, conventions)
- People facts (roles, names, relationships)
- Explicit rules or directives from the user

Summary: {summary}
Key Points: {key_points}

Return ONLY a valid JSON array (empty array if nothing worth storing):
[
  {{
    "subject": "<who/what the fact is about>",
    "content": "<the fact, stated clearly>",
    "category": "<category>",
    "confidence": <0.0-1.0>
  }}
]

Categories (use the RIGHT one — this affects how facts are loaded):
""" + TIER1_CATEGORY_GUIDANCE + """
- "technical" — Architecture, implementation, or project-specific knowledge. Loaded only when relevant.
- "concept" — General knowledge, research findings, theoretical insights. Loaded only when relevant.
- "tool" — Tool/library behavior, gotchas, configuration. Loaded only when relevant.

IMPORTANT: "rule" is for user-stated directives ONLY. Research findings, observations,
debug lessons, and architecture patterns should be "technical" or "concept".
If in doubt between "rule" and something else, choose the something else.

Only include facts genuinely useful across future conversations.
Skip transient, trivial, or already-known information.
Max 5 facts."""


class FactExtractor:
    """Extracts and stores facts from episode summaries.

    Listens to episode_summarized events. Calls LLM to identify facts,
    deduplicates against existing facts, stores new ones.
    Max 5 facts per episode.
    """

    _graph_linker: GraphLinker | None = None  # for callers that skip __init__

    def __init__(
        self,
        heart: Heart,
        settings: Settings,
        bus: EventBus | None,  # F051.5: nullable for direct-invocation paths (ingest)
        llm_client: LLMClient | None = None,
        dedup_via_search: bool = True,
        graph_linker: GraphLinker | None = None,
    ):
        """
        Args:
            dedup_via_search: when True (production default), pre-checks
                ``find_similar_facts(content)`` (raw cosine, audit S1)
                against ``fact_dedup_threshold`` before calling
                ``Heart.learn``. F051.5 ingest sets this False to skip the
                Leg-1 probe entirely during bulk ingest (the historical
                "RRF≈1.0 on a near-empty corpus" failure no longer applies
                — cosine is corpus-size-independent — but skipping a probe
                per ingested row is still the right call for bulk loads).
                Heart.learn's native cosine (Leg-2) dedup still runs
                regardless.
            graph_linker: links each episode's facts to it after they are
                stored. None (direct ingest) links nothing.
        """
        self._heart = heart
        self._settings = settings
        self._bus = bus
        self._llm = llm_client
        self._dedup_via_search = dedup_via_search
        self._graph_linker = graph_linker
        self._enumerative_extractor = None  # lazily initialized singleton (codex r6)
        if bus is not None:
            bus.on("episode_summarized", self.handle)

    async def _confirm_dedup(self, existing_content: str, candidate_content: str) -> bool | None:
        """F377: confirm an RRF-flagged duplicate before skipping the write.

        The hybrid-search (RRF) pre-check over-dedups high-lexical-overlap
        semantic opposites ("MRR -5%" vs "+5%"). When the tiebreaker flag is on,
        a same-vs-distinct Haiku classifier confirms the verdict. Returns True if
        the candidate should be deduped (skipped), False if it was judged DISTINCT
        and should be stored. Fails open to dedup (flag off, or None verdict) so a
        tiebreaker outage never changes legacy behaviour. Shared by both dedup
        sites so they cannot drift (cf. #354). With exact-day dates a None
        verdict on other words (``_claim_tokens``) returns None: no verdict,
        neither deduped nor DISTINCT."""
        # `is True` (not truthiness): real Settings stores a bool, so this only
        # activates on an explicit True and stays off for duck-typed/Mock
        # settings whose auto-attr is truthy but not the literal True (codex P2;
        # bare-MagicMock truthiness is a known test footgun).
        if getattr(self._settings, "fact_dedup_tiebreaker_enabled", False) is not True:
            return True
        verdict = await self._heart.facts.is_distinct_fact(existing_content, candidate_content)
        if verdict is True:
            logger.debug(
                "F377 tiebreaker: DISTINCT — storing despite RRF dup: %s",
                candidate_content[:50],
            )
            return False
        if verdict is None:
            if self._exact_days_on() and _claim_tokens(existing_content) != _claim_tokens(candidate_content):
                logger.warning("F377 tiebreaker gave no verdict on another claim; the candidate is kept")
                return None
            logger.warning("F377 tiebreaker gave no verdict; failing open, the candidate is deduped")
        return True

    async def _resolve_dedup(
        self,
        content: str,
        candidate_event_date: "date | None",
        category: str | None = None,
        candidate_interval: HasInterval | None = None,
        unjudged_ids: list[UUID] | None = None,
    ) -> "tuple[UUID | None, list[UUID]]":
        """Resolve the Leg-1 dedup decision for a candidate.

        Returns ``(canonical_id, exclude_ids)``:
        - ``canonical_id`` is the existing fact to dedup against, or ``None`` to
          store the candidate as new.
        - ``exclude_ids`` are above-threshold hits the tiebreaker judged DISTINCT;
          the caller must pass them to ``Heart.learn(exclude_ids=...)`` so the
          native-cosine (Leg-2) dedup cannot silently re-merge them and undo the
          DISTINCT verdict (codex P2).

        Exact-day dates: a hit the tiebreaker gave no verdict on, with other
        words, is appended to ``unjudged_ids`` (when given) and not deduped;
        the caller passes it to ``Heart.learn(unjudged_ids=...)`` so Leg 2
        keeps the pair too instead of confirming it unjudged.

        Audit S1 (2026-06-09): the probe is ``find_similar_facts`` (raw
        cosine), NOT ``search_facts`` (RRF). RRF scores encode rank, not
        closeness — the nearest fact scored ~0.98 at limit=1 no matter how
        dissimilar, so ``score > fact_dedup_threshold`` fired for virtually
        every candidate once one embedded fact existed. That made the Haiku
        tiebreaker the *only* real gate (every candidate paid an LLM call,
        and a tiebreaker outage silently dropped all candidate facts) and,
        with the flag off, suppressed nearly all extractor writes. Raw
        cosine restores a calibrated threshold; the tiebreaker now runs only
        on genuinely-close pairs. ``fact_dedup_threshold`` (default 0.92) is
        therefore now a COSINE threshold. The single distance-ordered top-5
        probe also replaces the old limit=1 + limit=5 two-pass dance — that
        existed to compensate for the supersession filter's re-sort of RRF
        scores (#469/#470), which the raw-cosine probe bypasses entirely
        (superseded facts are inactive and never returned).

        Hits whose ``event_date`` differs from the candidate are skipped
        (F075: distinct dates = distinct events). For a person/preference/rule
        candidate, hits in other categories are skipped too: folding a profile
        fact into an identical technical one (the enumerative extractor stores
        the same statement as technical) loses it from the profile. Only the
        top 5 are probed; Leg 2 (``_find_duplicate``) applies the same filter
        in SQL, so a tier-1 duplicate below five technical hits is still found
        there. Shared by both producer paths (cf. #354)."""
        distinct_ids: list[UUID] = []
        if not self._dedup_via_search:
            return None, distinct_ids
        # `is True` so a truthy Mock/duck-typed setting can't widen the search
        # or trip the await-a-mock path (codex P2 / MagicMock footgun).
        tiebreaker = getattr(self._settings, "fact_dedup_tiebreaker_enabled", False) is True
        threshold = self._settings.fact_dedup_threshold

        # Single raw-cosine probe: similarity-descending, active facts only,
        # no access-tracking side effects (audit S9). Embed failure → [] →
        # store (Leg-2 also degrades on embed failure; consistent).
        # Codex r11 (F086): exclude exemplar rows so a conversational fact is
        # never confirm-dropped against a backfilled utterance\nlabel row here,
        # bypassing _learn's label-aware two-sided guard.
        hits = await self._heart.find_similar_facts(
            content, limit=5, exclude_sources=("exemplar_extractor", OUTSIDE_REPORT_SOURCE)
        )

        profile_only = category in TIER1_FACT_CATEGORIES
        for cand in hits:
            if cand.score is None or cand.score <= threshold:
                break  # similarity-descending: nothing further can clear it
            if self._event_date_differs(cand, candidate_event_date, candidate_interval):
                continue  # F075: distinct dates = distinct events
            if self._exact_days_on() and name_different_periods(cand.content, content, cand, candidate_interval):
                continue  # exact-day dates: a month or a year is undated, so read it from the text
            if self._exact_days_on() and (
                compare_assertions(cand, candidate_interval or Interval(None, None), cand.content, content) != "confirm"
            ):
                continue  # move rules: another start or kind is never confirmed here; Leg 2 and the resolvers judge it
            if profile_only and cand.category not in TIER1_FACT_CATEGORIES:
                continue  # a profile fact is never folded into a non-profile one
            confirmed = await self._confirm_dedup(cand.content, content)
            if confirmed is None:
                if unjudged_ids is not None:
                    unjudged_ids.append(cand.id)
                continue
            if confirmed:
                return cand.id, distinct_ids
            distinct_ids.append(cand.id)  # tiebreaker judged DISTINCT
            # Legacy (flag off) examines only the top hit; _confirm_dedup
            # fails open to dedup when the flag is off, so reaching here
            # with tiebreaker off is impossible — the guard is defensive.
            if not tiebreaker:
                break
        return None, distinct_ids

    async def _episode_ref_time(self, episode_id: str | None) -> datetime | None:
        """097: the reference time of an episode's facts, its ``started_at``.

        Every fact the episode yields is stored with it as ``mentioned_at``, and
        the enumerative extractor resolves relative dates against it. None when
        there is no episode or it cannot be read: the facts are still stored,
        and readers fall back to ``learned_at``.
        """
        uid = _parse_episode_uuid(episode_id)
        if uid is None:
            return None
        try:
            started_at = (await self._heart.get_episode(uid)).started_at
        except ValueError:  # Heart.get_episode: the episode does not exist
            logger.debug("No reference time: episode %s not found", episode_id)
            return None
        except Exception:
            logger.warning(
                "No reference time for episode %s: reading it failed; its facts get no mentioned_at",
                episode_id,
                exc_info=True,
            )
            return None
        return started_at if isinstance(started_at, datetime) else None

    def _intervals_on(self) -> bool:
        """097 flag W. `is True`, so a duck-typed settings object never enables it."""
        return getattr(self._settings, "temporal_intervals_enabled", False) is True

    def _exact_days_on(self) -> bool:
        return exact_day_dates_on(self._settings)

    @staticmethod
    def _event_date_differs(
        hit: "FactSummary", candidate_event_date: "date | None", candidate_interval: HasInterval | None = None
    ) -> bool:
        """F075: True when both sides carry a distinct event_date (= distinct
        events, never a duplicate), or when their intervals share no day (the
        same stay in April and in July, or a July day outside an April stay; a
        span on one side at least). Missing dates on either side → not distinct."""
        return (
            candidate_event_date is not None
            and hit.event_date is not None
            and candidate_event_date != hit.event_date
        ) or (
            candidate_interval is not None
            and (is_span(hit) or is_span(candidate_interval))
            and interval_relation(hit, candidate_interval) == "coexist"
        )

    async def extract_and_store(
        self,
        summary: dict,
        episode_id: str,
        transcript: str | None = None,
        candidate_facts: list | None = None,
        session_id: str | None = None,
    ) -> list[UUID]:
        """F051.5: Public direct-invocation entry point.

        Mirrors the body of handle(): dispatches to candidate_facts path if
        pre-extracted facts present, else falls back to LLM extraction.
        Returns the list of fact UUIDs that materially exist after this call:
        newly-stored UUIDs PLUS canonical UUIDs of dedup-skipped facts (so
        ingest provenance can map gold IDs to the canonical fact regardless
        of which session originally stored it).

        ``candidate_facts`` is accepted as an explicit param because
        production handle() reads it from ``event.data`` (top-level), NOT
        from ``summary``. When ingest invokes directly with summary that
        already contains the candidates, leave candidate_facts=None and
        extract_and_store falls back to ``summary.get("candidate_facts")``.

        ``handle()`` discards the return value; ingest paths consume it.

        ``session_id`` is the episode's session: the enumerative leg does not
        run for a background session (``is_background_session``). None, as
        direct callers pass it, counts as a conversation.
        """
        if not summary:
            return []

        # F086: exemplar streams route modal, checked BEFORE R1 (R1's density
        # heuristic does not fire on label-streams; this one does, and is
        # parse-only — zero LLM).
        if (
            getattr(self._settings, "exemplar_extraction_enabled", False)
            and transcript
            and is_exemplar_stream(transcript, getattr(self._settings, "exemplar_density_threshold", 0.8))
        ):
            try:
                n = await ingest_exemplars(
                    self._heart, self._settings, transcript,
                    _parse_episode_uuid(episode_id), self._heart.agent_id, logger,
                )
                if n > 0:
                    return []  # arch-review I2: extract_and_store -> list[UUID]; ids not tracked here
                logger.warning(
                    "F086: exemplar leg stored 0 facts for episode %s — falling back to legacy path",
                    episode_id,
                )
                # fall through: zero exemplar facts stored — legacy path
                # ensures the episode's facts are never silently dropped.
            except Exception:
                logger.warning("F086 exemplar leg failed; falling through to legacy", exc_info=True)

        ref_time = await self._episode_ref_time(episode_id)

        # 064 R1.1 modal routing: with the flag on, an ENUMERABLE transcript
        # routes fact storage through the enumerative leg INSTEAD of the
        # candidate/summary leg (modal, not additive — summary-path facts have
        # no conflict-slot keys, so R2 could never merge them with their
        # enumerative paraphrases; storing both would mint permanent variant
        # pairs, devil-2 #3). Narrative transcripts keep today's path exactly.
        # One carve-out: summarizer candidates in the profile categories
        # (person/preference/rule) are still stored. They are the only automatic
        # source of profile facts, and they have no enumerative twin in their
        # category: the enumerative schema offers only technical/concept/tool
        # and remaps a drifted profile label to technical.
        # Background sessions (DAG summaries, subtasks, heartbeat, continuation,
        # job reports) never take this leg: their transcripts are generated
        # prompts full of "Key: value" lines and lists, not knowledge a user
        # supplied. Their candidates take the normal path below.
        if (
            getattr(self._settings, "extraction_enumerative_enabled", False) is True
            and getattr(self._settings, "enumerative_classifier", "heuristic") != "off"
            and transcript
            and self._llm is not None
            and not is_background_session(session_id)
        ):
            from nous.handlers.enumerative_extractor import EnumerativeExtractor, is_enumerable
            if is_enumerable(transcript, self._settings.enumerative_density_threshold):
                stored_ids: list[UUID] = []
                try:
                    if getattr(self, "_enumerative_extractor", None) is None:
                        self._enumerative_extractor = EnumerativeExtractor(
                            heart=self._heart, settings=self._settings,
                            llm_client=self._llm, embedder=getattr(self._heart, "_embeddings", None),
                        )
                    ex = self._enumerative_extractor
                    stored_ids = await ex.process_transcript(
                        transcript, _parse_episode_uuid(episode_id), ref_time=ref_time
                    )
                    logger.info("R1: stored %d enumerative facts for episode %s", len(stored_ids), episode_id)
                    if not stored_ids:
                        logger.warning(
                            "R1: enumerative leg stored 0 facts for episode %s — falling back to legacy path",
                            episode_id,
                        )
                    # fall through: zero enumerative facts stored (e.g. API failure
                    # swallowed by call_background_llm_structured) — legacy path
                    # ensures the episode's facts are never silently dropped.
                    # Variant-safety: 0 stored means no summary/enumerative
                    # variant pairs can form.
                except Exception:
                    logger.exception(
                        "R1 enumerative extraction failed for episode %s — falling back to legacy path",
                        episode_id,
                    )
                    # process_transcript catches per-chunk failures internally and returns
                    # partial results; reaching this except means nothing was stored, so
                    # the legacy fallback cannot create variant pairs.
                if stored_ids:
                    # Outside the try: a failure while storing the profile
                    # candidates must not reach the legacy fallback, which would
                    # store every candidate beside the enumerative facts.
                    cands = candidate_facts if candidate_facts is not None else summary.get("candidate_facts", [])
                    profile = [c for c in cands if isinstance(c, dict) and c.get("category") in TIER1_FACT_CATEGORIES]
                    if self._exact_days_on() and any(c.get("valid_from") for c in profile):
                        profile = await self._drop_listed_states(profile, stored_ids)
                    if profile:
                        stored_ids = stored_ids + await self._store_candidate_facts(
                            profile, episode_id, transcript=transcript, ref_time=ref_time
                        )
                    return stored_ids

        # Legacy path — byte-identical to today.
        cands = candidate_facts if candidate_facts is not None else summary.get("candidate_facts", [])
        if cands:
            return await self._store_candidate_facts(
                cands, episode_id, transcript=transcript, ref_time=ref_time
            )
        # Fallback: LLM extraction
        candidates = await self._extract_facts(summary)
        if not candidates:
            return []
        return await self._store_extracted_facts(candidates, episode_id, transcript, ref_time=ref_time)

    async def _drop_listed_states(self, profile: list[dict], stored_ids: list[UUID]) -> list[dict]:
        """Exact-day dates, list route: drop a profile candidate with a start only when a live row the list leg
        stored states the same claim over the same interval, and both are the user's own home (``_home_of``) in the
        same place with no visit: never another actor ("the user's office/sister moved to"), "moved from" or a retired
        row (Codex round-7 answers, item 2). Beside its keyed twin, an unkeyed copy is a second home and the start
        correction finds two states and abstains (live gate res-1|list). Anything not verified a duplicate is kept:
        a partial list must not lose a fact. The slot needs no check: a profile candidate carries no keys, and only
        two different full keys conflict (``_retracts_start``).
        shortcut: one read per stored id; batch it if list episodes with a dated profile candidate grow large."""
        rows = []
        for fid in stored_ids:
            try:
                rows.append(await self._heart.get_fact(fid))
            except Exception:  # an unread row verifies nothing: the candidates it might duplicate are kept
                logger.debug("List-route duplicate check: could not read fact %s", fid, exc_info=True)

        def home(text: str) -> str | None:  # the place of the user's own home, never a visit
            found = _home_of(text)
            return None if found is None or _VISIT_VERB.search(text) else found[0]

        def listed(c: dict) -> bool:  # the same interval and the same claim marks ("lives in X" ~ "moved to X")
            content = str(c.get("content") or "")
            span = (as_date(c.get("valid_from")), as_date(c.get("valid_to")))
            marks, place = claim_marks(content), home(content)
            return (
                span[0] is not None
                and place is not None
                and bool(marks - {"~"})
                and any(
                    r.active is True
                    and r.superseded_by is None
                    and (r.valid_from, r.valid_to) == span
                    and claim_marks(r.content or "") == marks
                    and home(r.content or "") == place
                    for r in rows
                )
            )

        return [c for c in profile if not listed(c)]

    async def _learn_one(
        self, fact_input: FactInput, exclude_ids: list[UUID], episode_id: str, unjudged_ids: list[UUID] | None = None
    ) -> FactDetail | FactRejected | None:
        """Store one fact of an episode. None when it could not be stored (a
        lock timeout, a lost connection): that is logged, and it does not cost
        the rest of the episode's facts. Shared by both producer paths."""
        try:
            if unjudged_ids:  # exact-day dates only (_resolve_dedup)
                return await self._heart.learn(fact_input, exclude_ids=exclude_ids, unjudged_ids=unjudged_ids)
            if exclude_ids:
                return await self._heart.learn(fact_input, exclude_ids=exclude_ids)
            return await self._heart.learn(fact_input)
        except Exception:
            logger.exception("Could not store a fact from episode %s", episode_id)
            return None

    async def _store_extracted_facts(
        self,
        candidates: list[dict],
        episode_id: str,
        transcript: str | None,
        *,
        ref_time: datetime | None = None,
    ) -> list[UUID]:
        """F051.5: LLM-fallback storage path, refactored to track UUIDs.

        Mirrors the loop body of pre-F051.5 handle() lines 108-139 verbatim,
        with the addition of ``stored_ids`` accumulation across both
        dedup-skip and successful-store branches (P2-fix per spec §7).

        097: ``ref_time`` becomes every fact's ``mentioned_at``. The fallback
        prompt asks for no interval, so ``valid_*`` are never read here.
        """
        stored_ids: list[UUID] = []
        stored = 0
        # F075 + coverage fix: partition dated/stable and cap each pool via the
        # shared helper so the stable cap (5, or candidate_facts_stable_limit when
        # extraction_coverage_broadened) never drifts from the summarizer /
        # candidate-facts storage path. The _EXTRACT_PROMPT fallback schema has no
        # event_date, so "dated" candidates here would be LLM hallucination (rare);
        # the helper partitions defensively regardless.
        capped = cap_candidate_facts(candidates, self._settings)
        for fact in capped:
            confidence = fact.get("confidence", 0.7)
            if confidence < 0.6:
                logger.debug("Skipping low-confidence fact: %s", fact.get("content", "")[:50])
                continue

            # F075: normalize candidate event_date BEFORE dedup compare so we
            # don't trip on LLM format drift (raw "2024-3-10" vs validated
            # date(2024,3,10) would be unequal as strings). Round-trip
            # through FactInput's validator: get back a date | None.
            dates = FactInput(content="_", event_date=fact.get("event_date"))
            candidate_event_date = dates.event_date

            # Dedup: check if similar fact exists (production paraphrase guard).
            # _resolve_dedup examines all above-threshold RRF hits (F377) and
            # applies the F075 distinct-event_date bypass; None = store as new.
            content = fact.get("content", "")
            unjudged_ids: list[UUID] = []
            canonical, exclude_ids = await self._resolve_dedup(
                content, candidate_event_date, fact.get("category"), dates, unjudged_ids
            )
            if canonical is not None:
                stored_ids.append(canonical)
                logger.debug(
                    "Dedup skip — adding canonical UUID %s for content: %s",
                    canonical, content[:50],
                )
                continue

            # F075 (arch P2-1): the fallback _EXTRACT_PROMPT has no event_date
            # field, so any dated candidate here is best-effort and we should
            # NOT stamp classified_at — those rows must remain backfill-eligible.
            # The summarizer's _store_candidate_facts path DOES stamp because
            # its prompt explicitly asks for the field (see Layer 1a in spec).
            classified_at = (
                datetime.now(UTC)
                if (
                    getattr(self._settings, "temporal_extraction_enabled", False)
                    and candidate_event_date is not None
                )
                else None
            )
            # Store — P1-8 fix: pass category from LLM response.
            # F022 orphan-rate audit fix: tag the fact with its source
            # episode, which _link_to_episode reads.
            fact_input = FactInput(
                subject=fact.get("subject", "unknown"),
                content=content,
                source="fact_extractor",
                confidence=confidence,
                category=fact.get("category"),
                source_text=transcript,  # F025 P2-E
                source_episode_id=_parse_episode_uuid(episode_id),
                event_date=candidate_event_date,
                event_date_classified_at=classified_at,
                mentioned_at=ref_time,
            )
            # F377: exclude tiebreaker-DISTINCT hits from native (Leg-2) dedup so
            # learn can't re-merge what the tiebreaker already cleared.
            result = await self._learn_one(fact_input, exclude_ids, episode_id, unjudged_ids)
            if result is None:
                continue
            if isinstance(result, FactRejected):
                logger.debug("Admission rejected extracted fact: %s", content[:50])
                continue
            stored_ids.append(result.id)
            stored += 1

        if stored:
            logger.info("Extracted %d facts from episode %s", stored, episode_id)
        return stored_ids

    async def handle(self, event: Event) -> None:
        """Handle episode_summarized — extract and store facts.

        008.4: If candidate_facts present in event data, store them directly
        without calling the LLM. Falls back to LLM extraction otherwise.
        """
        summary = event.data.get("summary", {})
        if not summary:
            return

        # F025 P2-E: Extract transcript for fact grounding
        transcript = event.data.get("transcript")

        try:
            # F051.5: delegate to the directly-invocable core. Pass
            # event.data.candidate_facts explicitly because production paths
            # carry them at the event-data level, NOT inside summary.
            # The UUIDs are read by the episode links and the outside-content shadow count below.
            fact_ids = await self.extract_and_store(
                summary=summary,
                episode_id=event.data.get("episode_id", "?"),
                transcript=transcript,
                candidate_facts=event.data.get("candidate_facts", []),
                session_id=event.session_id,
            )
        except Exception:
            logger.exception("Fact extraction failed for episode %s", event.data.get("episode_id"))
            return
        await self._link_to_episode(event.data.get("episode_id"), fact_ids)
        # Outside-content shadow: the count is the ids extraction returned (new facts, and existing
        # facts a candidate was deduplicated to; the exemplar leg returns none). Nothing stored changes.
        if event.data.get("outside_tools"):  # absent with the mode off: nothing else is read
            await log_outside_content_shadow(
                self._settings, self._bus, event,
                extractor="fact_extractor", facts=len(fact_ids), episode_id=event.data.get("episode_id"),
            )

    async def _link_to_episode(self, episode_id: str | None, fact_ids: list[UUID]) -> None:
        """Link the episode's facts to it: those stored from it, and ``fact_ids``, which also name older facts it
        stated again. The summarizer links before these facts exist, so without this they had no link."""
        uid = _parse_episode_uuid(episode_id)
        if self._graph_linker is None or uid is None:
            return
        try:
            async with self._graph_linker.db.session() as session:
                rows = await session.execute(
                    select(Fact.id)
                    .where(
                        Fact.agent_id == self._graph_linker.agent_id,
                        Fact.active.is_(True),
                        Fact.source.is_distinct_from("exemplar_extractor"),
                        or_(Fact.source_episode_id == uid, Fact.id.in_(fact_ids)),
                    )
                    .order_by(Fact.id)
                )
                await self._graph_linker.link_episode_deterministic(
                    episode_id=uid, decision_ids=[], fact_ids=list(rows.scalars()), session=session
                )
                await session.commit()
        except Exception:  # the facts are stored; the sleep phase F057 links what is missing
            logger.warning("Could not link the facts of episode %s to it", episode_id, exc_info=True)

    async def _store_candidate_facts(
        self,
        candidates: list[str | dict],
        episode_id: str,
        transcript: str | None = None,
        *,
        ref_time: datetime | None = None,
    ) -> list[UUID]:
        """008.4: Store pre-extracted candidate facts directly, with dedup.

        Accepts both structured dicts (with subject/category/content) and
        plain strings for backward compatibility.

        F051.5: returns list of fact UUIDs that materially exist after this
        call — newly-stored UUIDs PLUS canonical UUIDs of dedup-skipped
        facts. handle() callers ignore the return; ingest paths consume it.

        097: ``ref_time`` (the episode start) becomes every fact's
        ``mentioned_at``. Under flag W a candidate's ``valid_from``/``valid_to``
        are read too; with W off they are ignored, as the prompt never asks.
        """
        stored_ids: list[UUID] = []
        stored = 0
        intervals = self._intervals_on()
        # F075 + coverage fix: shared partition/cap helper (single source of
        # truth so the stable cap matches the summarizer + the LLM-fallback path,
        # rather than re-truncating a broadened merge back to 5).
        capped = cap_candidate_facts(candidates, self._settings)
        for item in capped:
            # Handle both structured dicts and plain strings
            raw_dates: dict[str, Any] = {}
            if isinstance(item, dict):
                content = item.get("content", "")
                subject = item.get("subject")
                category = item.get("category")
                # F075: normalize candidate event_date through the validator so
                # the dedup compare is type-safe (date == date, not str == str).
                raw_dates["event_date"] = item.get("event_date")
                if intervals:
                    raw_dates["valid_from"] = item.get("valid_from")
                    raw_dates["valid_to"] = item.get("valid_to")
            else:
                content = item
                subject = None
                category = None
            dates = FactInput(content="_", **raw_dates)
            candidate_event_date = dates.event_date

            if not content or not str(content).strip():
                continue

            # Dedup: check if similar fact exists. _resolve_dedup examines all
            # above-threshold RRF hits (F377) + the F075 distinct-date bypass;
            # None = store as new.
            unjudged_ids: list[UUID] = []
            canonical, exclude_ids = await self._resolve_dedup(
                content, candidate_event_date, category, dates, unjudged_ids
            )
            if canonical is not None:
                stored_ids.append(canonical)
                logger.debug("Dedup skip (candidate) — adding canonical UUID %s for: %s", canonical, content[:50])
                continue

            # F075: producer-path classification marker — gated on flag.
            # The summarizer's prompt DOES include event_date (Layer 1a in spec)
            # so the "classified, no date found" terminal-state contract applies
            # (NOT NULL classified_at + NULL event_date = "we tried, no date").
            #
            # BUT: do NOT stamp when the LLM emitted a date the validator
            # dropped as malformed (e.g. "2024-3-10", "March 10"). Stamping
            # there would permanently lock the row out of F075.1 backfill even
            # though a real date was present — a silent, permanent data loss
            # on exactly the rows F075 exists to capture (SFH final-review
            # Medium). Leave classified_at NULL so backfill can retry it.
            flag_on = getattr(self._settings, "temporal_extraction_enabled", False)
            date_dropped = date_was_dropped(raw_dates, dates)
            classified_at = datetime.now(UTC) if (flag_on and not date_dropped) else None
            # F022 orphan-rate audit fix: tag candidate facts with their
            # source episode (same change as the LLM-fallback path above).
            fact_input = FactInput(
                content=content,
                subject=subject or "unknown",
                category=category,
                source="episode_summarizer",
                confidence=0.8,  # Default confidence for LLM-extracted candidates
                source_text=transcript,  # F025 P2-E
                source_episode_id=_parse_episode_uuid(episode_id),
                event_date=candidate_event_date,
                event_date_classified_at=classified_at,
                valid_from=dates.valid_from,
                valid_to=dates.valid_to,
                mentioned_at=ref_time,
            )
            # F377: exclude tiebreaker-DISTINCT hits from native (Leg-2) dedup.
            result = await self._learn_one(fact_input, exclude_ids, episode_id, unjudged_ids)
            if result is None:
                continue
            if isinstance(result, FactRejected):
                logger.debug("Admission rejected candidate fact: %s", content[:50])
                continue
            stored_ids.append(result.id)
            stored += 1

        if stored:
            logger.info(
                "Stored %d candidate facts from episode %s",
                stored,
                episode_id,
            )
        return stored_ids

    async def _extract_facts(self, summary: dict[str, Any]) -> list[dict[str, Any]]:
        """Call LLM to extract facts from episode summary."""
        if not self._llm:
            return []

        summary_text = summary.get("summary", "")
        key_points = ", ".join(summary.get("key_points", []))

        if not summary_text:
            return []

        prompt = _EXTRACT_PROMPT.format(summary=summary_text, key_points=key_points)

        text = await call_background_llm(
            self._llm,
            model=self._settings.background_model,
            system_prompt="You are extracting facts from an AI agent's conversation summary.",
            user_message=prompt,
            max_tokens=1500,
            purpose="fact_extractor",
        )

        if not text:
            return []

        try:
            return parse_llm_json(text)
        except json.JSONDecodeError:
            logger.warning("Fact extraction response was not valid JSON (%d chars); no facts extracted", len(text))
            return []
