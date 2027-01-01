"""Fact management — semantic memory (what we know).

Manages facts with provenance, deduplication, superseding, and contradiction.
All methods follow Brain's session injection pattern (P1-1).
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import logging
import re
import time
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from nous.brain.embeddings import _REEMBED_MAX_PER_CYCLE, EmbeddingProvider, embed_query, reembed_rows
from nous.brain.vector_slot import slot as vector_slot
from nous.heart import replacement
from nous.heart.admission import AdmissionController, AdmissionResult
from nous.heart.keys import is_keyable_entity, normalize_key
from nous.heart.schemas import (
    OUTSIDE_REPORT_SOURCE,
    ContradictionWarning,
    FactDetail,
    FactInput,
    FactRejected,
    FactSummary,
)
from nous.heart.search import (
    VECTOR_LEG_EF_SEARCH,
    VECTOR_LEG_MAX_SCAN_TUPLES,
    has_vector_input,
    hybrid_search,
    hybrid_search_multi,
    set_local_ef_search,
)
from nous.heart.temporal import (
    HasInterval,
    Interval,
    IntervalRelation,
    as_date,
    claim_marks,
    close_before,
    compare_assertions,
    day_mentions,
    displaces,
    exact_day_dates_on,
    interval_relation,
    is_span,
    name_different_periods,
    named_days,
    names_day,
    one_interval,
    period,
    restates,
)
from nous.storage.database import Database
from nous.storage.models import Episode, Event, Fact, FactEntityKey, GraphEdge
from nous.utils import note_stage_error

if TYPE_CHECKING:
    from nous.config import Settings
    from nous.handlers import LLMClient
    from nous.heart.actionability import ActionabilityClassifier
    from nous.heart.date_window import DateWindow

logger = logging.getLogger(__name__)

# R3.3 (F085) codex P2: entity-key vocabulary cache TTL, in seconds. Lives on
# the FactManager instance (see entity_key_vocabulary below) rather than a
# module-level cache keyed by instance, so writes from THIS process invalidate
# it immediately instead of waiting out the TTL.
_ENTITY_VOCAB_TTL_SECONDS = 300.0

# F086: has_exemplars() exists-probe cache TTL, in seconds. Same rationale
# and shape as _ENTITY_VOCAB_TTL_SECONDS above.
_EXEMPLAR_EXISTS_TTL_SECONDS = 300.0

# Strong references to fire-and-forget track_access tasks: the event loop keeps
# only weak ones, so an unreferenced task can be garbage-collected mid-flight.
_TRACK_ACCESS_TASKS: set[asyncio.Task] = set()
_REPLACEMENT_EXCLUDES = (
    OUTSIDE_REPORT_SOURCE,
    "exemplar_extractor",
    "contradiction_resolution",
    "cluster_consolidation",
    "consolidation",
)
_REPLACEMENT_TIMEOUT = 30
_REPLACEMENT_DB_TIMEOUT = 5
_REPLACEMENT_MAX_PENDING = 20
# How long access counting waits for one row lock before it drops its batch (``track_access``).
_TRACK_ACCESS_LOCK_MS = 1000
# How long access counting waits, in all, for the rows its first statement skipped (``track_access``).
_TRACK_ACCESS_RETRY_MS = 1500
# The same budget for a caller that awaits the count before it answers (a recall counting its own results).
_TRACK_ACCESS_AWAITED_RETRY_MS = 300

# The profile (tier-1) categories. The source of truth is
# nous.cognitive.context.TIER1_FACT_CATEGORIES, which heart cannot import
# (cognitive imports heart).
_TIER1_CATEGORIES = ("preference", "person", "rule")

# F027: classifier prompt. Exported so the F027 eval script
# (scripts/eval/eval_f027_supersession.py) tests the same prompt prod uses.
# Apply this decision tree IN ORDER, returning the first match. UPDATE is
# listed first to counter the empirically measured CONTRADICTION-bias
# (issue #382): a stronger judge model amplified the bias rather than fixing
# it, so the fix must live in the prompt framing.
_SUPERSESSION_CLASSIFIER_PROMPT_TEMPLATE = (
    "Compare these two facts and classify their relationship.\n\n"
    "OLD fact: {old}\n\n"
    "NEW fact: {new}\n\n"
    "Step 1 — Subject overlap test. Do the two facts describe the SAME subject and "
    "the SAME aspect/property of that subject? If they share keywords but actually "
    "talk about different subjects, different entities, or different aspects, "
    "return UNRELATED. (Surface word-overlap is NOT subject overlap.)\n\n"
    "Step 2 — If subjects overlap, apply this decision tree IN ORDER and return "
    "the FIRST matching label:\n\n"
    "  A. REFINEMENT — The NEW fact adds detail or specificity without "
    "contradicting the OLD fact. Both can be simultaneously true; the NEW fact is "
    "just narrower or more precise.\n\n"
    "  B. UPDATE — The property described is inherently MUTABLE over time "
    "(schedule, status, value, count, version, location, configuration, role, "
    "ownership, price, quantity), the NEW fact reflects the current state, and "
    "the OLD fact was likely correct at an earlier time. Use UPDATE when the two "
    "facts disagree about a mutable property and time passing could plausibly "
    "explain the difference.\n\n"
    "  C. CONTRADICTION — The property described is INHERENTLY FIXED (identity, "
    "definition, historical fact, mathematical/logical claim, intrinsic "
    "characteristic), AND the two facts make incompatible claims about it. "
    "Or: the property is mutable but the two facts both claim to describe the "
    "same point in time and yet disagree. Use CONTRADICTION sparingly — only "
    "when no temporal interpretation reconciles the two facts.\n\n"
    "Examples to disambiguate:\n"
    "- 'X meeting is at 3pm' vs 'X meeting is at 5pm' → UPDATE (schedules move)\n"
    "- 'API returns 200' vs 'API returns 500' → UPDATE (status changes)\n"
    "- 'Pi equals 3.14' vs 'Pi equals 4' → CONTRADICTION (math is fixed)\n"
    "- 'Tim works at Acme' vs 'Tim works at Globex' → UPDATE (employment changes)\n"
    "- 'The config file is settings.yaml' vs 'The config file is config.toml' → "
    "UPDATE (configuration changes)\n"
    "- 'Database uses Postgres' vs 'Cache uses Redis' → UNRELATED (different "
    "subsystems despite shared 'uses' verb)\n\n"
    "For `current_fact`: 'new' for UPDATE/REFINEMENT; for CONTRADICTION it is "
    "advisory only (the caller resolves by statement order, NOT by which claim "
    "is true); 'new' by default for UNRELATED."
)


# F027: JSON schema for structured supersession classifier output
# A band action (_band_action) as the verdict log's action; None and "duplicate" confirm, so the verdict is discarded.
_BAND_LOG_ACTIONS = {
    "refines": "edge_written",
    "contradiction": "edge_written",
    "supersede_old": "superseded",
    "unrelated": "kept_both",
    "deferred": "kept_both",
}


def _adjudicated_action(relation: str, lost: object) -> str:
    """The verdict log's action after ``_resolve_adjudicated``: a CONTRADICTION is flagged, an UPDATE keeps both."""
    return "superseded" if lost is not None else "edge_written" if relation == "CONTRADICTION" else "kept_both"


_SUPERSESSION_CLASSIFIER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "relation": {
            "type": "string",
            "enum": ["UPDATE", "CONTRADICTION", "REFINEMENT", "UNRELATED"],
            "description": "How the two facts relate to each other",
        },
        "current_fact": {
            "type": "string",
            "enum": ["new", "old"],
            "description": (
                "Which statement was made later / supersedes the other (advisory "
                "for CONTRADICTION — callers resolve by statement order)"
            ),
        },
        "confidence": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "description": "Confidence in this classification (0.0 to 1.0)",
        },
    },
    "required": ["relation", "current_fact", "confidence"],
}

# Exact-day dates (switch on only): an explicit correction, which the code validates before it replaces anything.
# The switch-off prompt and schema above are unchanged.
_CORRECTION_PROMPT_TEMPLATE = _SUPERSESSION_CLASSIFIER_PROMPT_TEMPLATE + (
    "\n\nOne more label, checked before Step 2: CORRECTION — the NEW fact explicitly says the OLD fact's "
    "claim was wrong ('Correction: ...', '... not ...', 'actually ...') and restates that same claim with a "
    "different date or value. Two facts that only disagree, or a change over time, are never a CORRECTION. "
    "For CORRECTION set `corrected_claim` to the OLD fact's value being corrected and `corrected_to` to the "
    "NEW fact's replacement: a date as YYYY-MM-DD, any other value as words copied exactly from that fact."
)
_CORRECTION_CLASSIFIER_SCHEMA: dict[str, Any] = {
    **_SUPERSESSION_CLASSIFIER_SCHEMA,
    "properties": {
        **_SUPERSESSION_CLASSIFIER_SCHEMA["properties"],
        "relation": {
            **_SUPERSESSION_CLASSIFIER_SCHEMA["properties"]["relation"],
            "enum": ["UPDATE", "CONTRADICTION", "REFINEMENT", "UNRELATED", "CORRECTION"],
        },
        "corrected_claim": {
            "type": "string",
            "description": "CORRECTION only: the OLD fact's corrected value (a date as YYYY-MM-DD, else its words)",
        },
        "corrected_to": {
            "type": "string",
            "description": "CORRECTION only: the NEW fact's replacement value (a date as YYYY-MM-DD, else its words)",
        },
    },
}
_CORRECTION_LABELS = frozenset(_CORRECTION_CLASSIFIER_SCHEMA["properties"]["relation"]["enum"])


# F377: Leg-1 dedup tiebreaker prompt. Purpose-built binary same-vs-distinct
# classifier (the supersession classifier above has no SAME/DUPLICATE label, so
# paraphrases map ambiguously). Used only when the RRF pre-check flagged a dup.
_DEDUP_TIEBREAKER_PROMPT_TEMPLATE = (
    "Two short facts were flagged as possible duplicates by keyword search. "
    "Decide whether they state the SAME fact or DIFFERENT facts.\n\n"
    "EXISTING fact: {existing}\n\n"
    "CANDIDATE fact: {candidate}\n\n"
    "Return DUPLICATE only if the candidate is a restatement or paraphrase of "
    "the existing fact with no materially different claim. Return DISTINCT if "
    "they differ in any value, sign, polarity, quantity, direction, entity, or "
    "time, or if one negates or contradicts the other — even when the wording "
    "is very similar (e.g. 'metric down 5%' vs 'metric up 5%' are DISTINCT)."
)

_DEDUP_TIEBREAKER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["DUPLICATE", "DISTINCT"],
            "description": "DUPLICATE if the candidate restates the existing fact; "
            "DISTINCT if it makes any materially different or contradictory claim.",
        },
    },
    "required": ["verdict"],
}


class ExemplarHit(NamedTuple):
    """F086: one row from fetch_exemplars_by_vector — a source='exemplar_extractor'
    fact ranked by cosine similarity to a query embedding."""

    id: UUID
    content: str
    similarity: float


# FactSummary fields that are NOT columns on the `Fact` ORM, so
# `FactManager.LEGACY_SUMMARY_FIELDS` must exclude them: `id`/`content` the
# caller already holds, `score` is search-time, and `recency_status`/
# `recency_date` are transient verdicts the recency resolver writes downstream.
_NOT_PERSISTED_FACT_FIELDS = frozenset({"id", "content", "score", "recency_status", "recency_date"})


def _temporal_kwargs(f: Fact) -> dict[str, Any]:
    """097: the event time and statement time every FactSummary / FactDetail builder
    copies off the row. One helper so a builder cannot carry two of the three."""
    return {"valid_from": f.valid_from, "valid_to": f.valid_to, "mentioned_at": f.mentioned_at}


def latest_statement_time(times: Iterable[datetime | None]) -> datetime | None:
    """The statement time of a derived fact: the latest of its sources' times, None when none is known.

    The caller passes ``COALESCE(mentioned_at, learned_at)`` for a source fact and ``ended_at`` for a
    source episode. A value that is not a datetime counts as unknown.
    """
    return max((t for t in times if isinstance(t, datetime)), default=None)


# Subjects that name a bucket, not an entity: many unrelated facts share them,
# so the legacy same-subject supersession path never runs for them.
_SENTINEL_SUBJECTS = frozenset({"lesson_learned", "daily_reflection", "reflection", "unknown"})

# Legacy same-subject supersession judges at most this many nearest candidates.
# F031 candidate pages read to refill the slots of pairs that name different event periods (exact-day dates).
_F031_PERIOD_PAGES = 5
# Bump when the period rule changes, so pairs skipped under the old rule are read again.
_F031_PERIOD_RULE = "w-exact-2"
# A skip record lapses after this many days, so a pair is read again even when nothing changed.
_F031_PERIOD_SKIP_DAYS = 30
# A number keeps its sign, currency symbol, decimal point and percent ("+5%" is not "-5%"); other punctuation
# and case are ignored, so a sentence-final "." does not count.
_CLAIM_TOKEN = re.compile(r"[-+\u2212]?[$\u20ac\u00a3\u00a5]?\d+(?:\.\d+)*[%$\u20ac\u00a3\u00a5]?|\w+")


def _claim_tokens(text: str) -> list[str]:
    """F031 MERGE: the words and signed numbers of ``text``, casefolded."""
    return _CLAIM_TOKEN.findall(text.casefold())


# The columns of a fact an F031 judgment rests on (FactManager._f031_state).
_F031_STATE_COLS = ("content", "valid_from", "valid_to", "event_date", "subject_key", "attribute_key")
# Keyed sweep, exact-day dates: a judged pair both keep (a move with S off, a flagged contradiction, a refused
# correction or displacement) is recorded under this event type and not judged again while its key holds. Bump
# the rule when the adjudicate policy changes.
_KEY_KEEP_EVENT = "key_sweep_keep_both"
_KEY_KEEP_RULE = "w-keyed-keep-4"
_KEY_KEEP_DAYS = 30
# Exact-day dates: a correction no judge ruled on at write (the key budget or the subject path's candidate cap was
# spent, or the reply was missing or malformed) is recorded under this event type and judged by the next sleep with
# budget (``retry_deferred_corrections``), at most this many a pass, for this many days; a judged record gets the done
# event, a pass that got no judgment the tried event (the least recently tried go first).
_CORRECTION_DEFER_EVENT = "correction_deferred"
_CORRECTION_DONE_EVENT = "correction_deferred_done"
_CORRECTION_TRIED_EVENT = "correction_deferred_tried"
_CORRECTION_DEFER_DAYS = 30
_CORRECTION_RETRY_MAX = 10
_SUBJECT_SUPERSESSION_CANDIDATES = 5
# A CORRECTION's new text must retract something: "not June 9", "actually", "Correction:", "instead of", "corrected
# from" (every reader runs with exact-day dates on only).
_RETRACTION = re.compile(r"\b(?:not|actually|correction|instead of|corrected from)\b", re.IGNORECASE)
_WRITTEN_YEAR = re.compile(r"(?<!\d)((?:19|20)\d\d)(?!\d)")
# The retraction bound to the claim right after it: "not" or "instead of", then at most two words ("not on the
# 15th of January", "not Lima", "instead of 15 January"), or "corrected from" and only words that name the earlier
# statement ("corrected from March 14", "corrected from the earlier stated March 14", live gate res-3), never another
# milestone ("corrected from the lease signing on March 14"). A "not" anywhere else ("..., not by train") binds
# nothing. "changed from" is a change of state (a move), not a retraction.
_EARLIER = r"the|an?|earlier|previously|originally|first|initially|stated|reported|given|said|mentioned|claimed"
_BOUND_RETRACTION = re.compile(
    rf"\b(?:(?:not|instead\s+of)(?:\s+[\w'-]+){{0,2}}|corrected\s+from(?:\s+(?:{_EARLIER})){{0,4}})\s+$",
    re.IGNORECASE,
)


# A start correction promotes only the user's own home (Codex round-3 answers item 2, round-4 answers item 2): the
# user, after nothing but auxiliaries or adverbs, moves to or lives in a named place ("The user lives in Valencia",
# "I actually moved to Valencia", "I've been living in Porto"). "moved from", "moved my office to", "my sister moved",
# "The user's sister ...", "works in" and "visited" are not; a visit anywhere in the clause or a row abstains.
_PLACE = r"[A-Z][\w'\u2019-]*(?:\s+[A-Z][\w'\u2019-]*)*"
_RESIDENCE = re.compile(
    r"(?i:(?:the\s+)?user|I(?:['\u2019](?:ve|m|d))?)\s+"
    r"(?i:(?:has|have|had|is|am|was|been|just|finally|actually|officially|now|already|really|eventually)\s+)*"
    rf"(?:(?i:(?P<move>moved|relocated)\s+(?:to|into))\s+(?P<to>{_PLACE})"
    rf"|(?i:live[sd]?|living|resides?|resided|based|settled)\s+(?i:in|at)\s+(?P<at>{_PLACE})"
    # "I moved on March 9": the move with no place of its own, a day right after "on" (never "moved on from ..."),
    # the rows' place stands
    r"|(?i:(?P<bare>moved|relocated)(?:\s+there)?\s+on)"
    r"(?=\s+(?:\d|(?i:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d)))"
)
_VISIT_VERB = re.compile(r"\b(?:visit\w*|trips?|flew|fly|flights?|travel\w*|stay\w*|holidays?|vacations?|went)\b", re.I)
# Reported or hedged speech: what someone else said, or what the user only believes, is no correction of the user's own.
# "as I said before" is the user's own word.
# A hedge also covers the next sentence of the same user message (``record_start_evidence``).
# shortcut: a word list ("I reckon", "if memory serves" are missed), and a hedge two sentences back, in an earlier
# message, or a quote opened in an earlier sentence is not seen; the judge still rules after it. Widen it if a live
# case slips through.
_HEARSAY = re.compile(
    r"\b(?:think|thinks|thought|believes?|believed|guess|heard|apparently|maybe|perhaps|probably|possibly|might"
    r"|suppose[ds]?|supposedly|unsure|uncertain|not\s+(?:sure|certain)|could\s+be\s+wrong|if\s+I\s+(?:remember|recall))\b"
    r"|(?<![\w'\u2019])(?!I\b|I['\u2019])\w+\s+(?:said|says|told|tells|wrote|writes|texted|texts|messaged|emailed)\b",
    re.IGNORECASE,
)
# A quotation mark (never an apostrophe inside a word, "I've"): quoted words are someone's, maybe not the user's own.
_QUOTED = re.compile(r"[\"\u201c\u201d]|(?<!\w)['\u2018]|['\u2019](?!\w)")
_FIRST_PERSON = re.compile(r"\bI\b")
_FIRST_PERSON_WORD = re.compile(r"i(?:['\u2019]\w+)?")  # "I", "I've", "I'm" as claim_marks reads them
# A user's sentence that may correct the start of a move ("..., not April 14", a day and the user's own home), kept at
# the episode's end under this event type as its place in the transcript and a digest, never its text: a start
# correction's only evidence (``record_start_evidence``). Never pruned.
_START_EVIDENCE_EVENT = "start_evidence"
# Codex round-7 answers, Q2: each user sentence that states the user's own home with a day ("I moved to Porto on March
# 14"), kept the same way under its own event type: the proof that two rows of one episode are one assertion.
_MOVE_ASSERTION_EVENT = "move_assertion"
# A start correction applied (Q2): the state, the row that replaced it and the corrector, so a duplicate move point of
# the state's assertion stored later joins that row without a second judgment.
_START_CORRECTED_EVENT = "start_corrected"
_START_SUCCESSOR_SOURCE = "start_correction"  # a successor derived by a start correction (round-7 answers, Q1(b))


class StaleFactError(RuntimeError):
    """Exact-day dates: a supersede or contradiction target retired or superseded since the caller read it."""


class _GroupRefused(Exception):
    """A start correction's group (the state and a duplicate move point) refused by the shared supersession."""
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[^\s\d])")  # not "Jan. 15" or "Apr. 2026"


def _home_of(text: str) -> tuple[str | None, bool] | None:
    """The place of the user's own home ``text`` opens with (``_RESIDENCE``), casefolded (None for "I moved on ..."),
    and whether it says the move ("moved to") rather than the living there; None when it does not open with one."""
    found = _RESIDENCE.match(text.lstrip())
    if found is None:
        return None
    place = found["to"] or found["at"]
    return (place.casefold() if place else None, bool(found["move"] or found["bare"]))


def _home_place(text: str) -> str | None:
    """The place of the user's own home ``text`` opens with, as written ("Porto"); None when it names none."""
    found = _RESIDENCE.match(text.lstrip())
    return found and (found["to"] or found["at"])


def _said_home(text: str) -> tuple[int, tuple[str | None, bool]] | None:
    """Where in ``text`` an "I" opens the user's own home (``_home_of``), the first such, and that home. Only the first
    "I" after the start or a colon or semicolon ("Sorry, I misspoke: I moved to ..."), never one an earlier "I" leads
    up to ("I wish I had moved", "I doubt I moved", "I'm not sure I moved")."""
    for part in re.finditer(r"[^:;]+", text):
        actor = _FIRST_PERSON.search(text, part.start(), part.end())
        if actor and (home := _home_of(text[actor.start() :])):
            return actor.start(), home
    return None


def _users_move(sentence: str) -> bool:
    """``sentence`` retracts something, names a day and has an "I" that opens the user's own home."""
    return bool(_RETRACTION.search(sentence)) and any(named_days(sentence)) and _said_home(sentence) is not None


def _retracts_at(text: str, starts: list[int]) -> bool:
    """A bound retraction ends right before one of ``starts`` (where ``text`` names the old claim)."""
    return any(_BOUND_RETRACTION.search(text, 0, i) for i in starts)


# Where a clause ends: sentence punctuation (not "Jan. 15" or "Apr. 2026"), or a joining word ("..., but ...").
_CLAUSE_BREAK = re.compile(r";|[.!?](?=\s+[^\s\d])|\b(?:but|and|while|whereas|although|though|because)\b", re.I)


def _clause_at(text: str, i: int) -> int:
    """The clause of ``text`` that position ``i`` falls in, counted from 0."""
    return sum(1 for m in _CLAUSE_BREAK.finditer(text) if m.start() < i)


def _clause_of(text: str, i: int) -> str:
    """The text of the clause of ``text`` that position ``i`` falls in (``_clause_at``)."""
    breaks = list(_CLAUSE_BREAK.finditer(text))
    start = max((m.end() for m in breaks if m.start() < i), default=0)
    return text[start : min((m.start() for m in breaks if m.start() >= i), default=len(text))]


# Migration 094: why a fact went inactive (heart.facts.deactivation_reason and
# its CHECK constraint chk_facts_deactivation_reason).
FactDeactivationReason = Literal["stale", "superseded", "merged", "removed", "user", "rollback"]


def mark_fact_inactive(fact: Fact, reason: FactDeactivationReason) -> None:
    """Deactivate ``fact`` and record when and why on the row.

    Keep the original transition time and reason, except that a later
    removal takes precedence over staleness for forgotten-note selection.
    """
    if fact.active is not False:
        fact.deactivated_at = datetime.now(UTC)
        fact.deactivation_reason = reason
    elif fact.deactivation_reason == "stale" and reason != "stale":
        fact.deactivation_reason = reason
    fact.active = False


class FactManager:
    """Manages semantic memory — what we know."""

    # Threshold for domain fact count before emitting compaction event
    DOMAIN_COMPACTION_THRESHOLD = 10

    # Re-emit threshold event every N facts above threshold
    DOMAIN_COMPACTION_INTERVAL = 5

    # Similarity range for contradiction detection (between dedup and unrelated)
    CONTRADICTION_SIMILARITY_MIN = 0.85
    CONTRADICTION_SIMILARITY_MAX = 0.95  # Above this is dedup, not contradiction

    def __init__(
        self,
        db: Database,
        embeddings: EmbeddingProvider | None,
        agent_id: str,
        admission_controller: AdmissionController | None = None,
        actionability_classifier: ActionabilityClassifier | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.db = db
        self.embeddings = embeddings
        self.agent_id = agent_id
        self._admission_controller = admission_controller
        # F027: LLM client for write-time supersession classifier
        self._llm: LLMClient | None = None
        self._llm_model: str = "claude-haiku-5-5"
        self._replacement_tasks: set[asyncio.Task] = set()
        self._replacement_slots = asyncio.Semaphore(2)
        self._replacements_closed = False
        self._replacement_bucket = -1
        self._replacement_calls = 0
        # F047: Actionability classifier for write-time verdict
        self._actionability_classifier = actionability_classifier
        # F056 #377: Settings injected so _find_duplicate can read
        # fact_native_cosine_threshold (was hardcoded 0.95). Optional
        # for backwards-compat; defaults to 0.95 when settings is None.
        self._settings = settings
        # 1a: advisory per-hour cap on in-band classifier (Haiku) calls.
        self._band_bucket: int = -1
        self._band_calls: int = 0
        # 064 R2: advisory per-hour cap on key-conflict classifier calls.
        self._key_bucket: int = -1
        self._key_calls: int = 0
        # R3.3 (F085) codex P2: entity-key vocabulary cache, invalidated at
        # both entity-row write sites (see entity_key_vocabulary below).
        self._entity_vocab_cache: tuple[frozenset[str], float] | None = None
        # codex P2 round 3: generation counter, bumped at both entity-row
        # write sites AND by learn()'s post-commit (per-call) invalidation.
        # entity_key_vocabulary() snapshots this before its DB round-trip and
        # only STORES its result if nothing bumped it in the meantime —
        # closes the "late store" race: a rebuild that STARTS before a write
        # invalidates the cache but FINISHES after can otherwise clobber the
        # cache with a stale result.
        #
        # codex P2 round 5: round 2 originally gated learn()'s post-commit
        # re-invalidation on a SHARED `self._entity_vocab_dirty` boolean —
        # that broke under two overlapping learn() calls with entity_keys,
        # since whichever call's `finally` ran first would clear the flag on
        # behalf of BOTH, silently skipping the second call's own post-commit
        # invalidation. Removed entirely; see learn()'s finally block, which
        # now checks its OWN call-local `input.entity_keys` instead of any
        # instance-shared state.
        self._entity_vocab_gen: int = 0

        # F086: has_exemplars() exists-probe cache, same TTL + generation-
        # counter shape as entity_key_vocabulary above. Invalidated in
        # learn()'s post-commit finally whenever input.source ==
        # "exemplar_extractor" (see _invalidate_exemplar_cache).
        self._exemplar_exists_cache: tuple[bool, float] | None = None
        self._exemplar_exists_gen: int = 0
        # has_outside_reports(): when it was last found that there is none. Cleared when one is stored here.
        self._no_outside_reports_at: float | None = None

    def _band_budget_ok(self) -> bool:
        """Advisory in-process per-hour cap on the in-band classifier. Returns
        False once the hourly budget is spent (band then falls open to confirm).
        Races are harmless for a cost cap, so no lock. 0/None disables."""
        cap = getattr(self._settings, "fact_band_classification_max_per_hour", 1000) if self._settings else 1000
        if not cap or cap <= 0:
            return True
        bucket = int(time.monotonic() // 3600)
        if bucket != self._band_bucket:
            self._band_bucket = bucket
            self._band_calls = 0
        if self._band_calls >= cap:
            return False
        self._band_calls += 1
        return True

    def _key_budget_ok(self) -> bool:
        """RC-5: advisory per-hour cap on key-conflict classifier calls.
        Mirrors _band_budget_ok. Spent budget => fail open to KEEP-BOTH."""
        cap = getattr(self._settings, "supersession_classifier_max_per_hour", 500) if self._settings else 500
        if not cap or cap <= 0:
            return True
        bucket = int(time.monotonic() // 3600)
        if bucket != self._key_bucket:
            self._key_bucket = bucket
            self._key_calls = 0
        if self._key_calls >= cap:
            return False
        self._key_calls += 1
        return True

    def _temporal_supersession_on(self) -> bool:
        """Flag S. `is True`, so a duck-typed settings object never enables it."""
        return getattr(getattr(self, "_settings", None), "temporal_supersession_enabled", False) is True

    def periods_differ(
        self,
        old_content: str | None,
        new_content: str | None,
        old: HasInterval | None = None,
        new: HasInterval | None = None,
    ) -> bool:
        """Exact-day dates (under W): the two texts name clearly different event periods ("in February
        2026" vs "in May 2026"). Always False with the switch off.

        A month or a year is no longer stored as a span with exact-day dates, so the pair is told apart
        from its text: never a duplicate and never a conflict, like intervals that share no day.
        When both facts carry structured dates (``old``/``new`` with a ``valid_from``) those decide.
        Shared by dedup, the write-time resolvers, the contradiction scan and the sleep phases.
        """
        return (
            self._exact_days_on()
            and bool(old_content and new_content)
            and name_different_periods(old_content, new_content, old, new)
        )

    def _exact_days_on(self) -> bool:
        """``exact_day_dates_on``; off, every write and sleep path here is main's."""
        return exact_day_dates_on(getattr(self, "_settings", None))

    def may_displace(self, old: HasInterval, new: HasInterval, *, corrected: bool = False) -> bool:
        """The one displacement check before an automatic deactivation or supersession of ``old`` by ``new``:
        ``displaces`` when exact-day dates are on and ``old`` carries a date (``period``); else True, main's."""
        if not self._exact_days_on() or period(old).valid_from is None:
            return True
        return displaces(old, new, corrected=corrected, moves_on=self._temporal_supersession_on())

    def _unsure(self, conf: float) -> bool:
        """A judged verdict too unsure to act on: with exact-day dates on, outside [0.8, 1] (so NaN too); off,
        main's ``conf < 0.8``."""
        return not 0.8 <= conf <= 1.0 if self._exact_days_on() else conf < 0.8

    def _invalid(self, conf: float, relation: str) -> bool:
        """With exact-day dates on, a confidence outside the schema's [0, 1] (or NaN) is no judgment at all, acted on
        by no fallback; off, main's (none is invalid). ``_judged`` already drops such a reply as malformed."""
        return self._exact_days_on() and relation != "CORRECTION" and not 0.0 <= conf <= 1.0

    def _judged(self, path: str, cls: dict | None) -> dict | None:
        """With exact-day dates on, a reply whose relation is not one of the schema's labels, or whose confidence is
        not a number in [0, 1], is malformed: logged as such and handled as a missing reply (retried, never recorded,
        flagged or penalised). Off, ``cls`` unchanged."""
        if not cls or not self._exact_days_on():
            return cls
        conf = cls.get("confidence")
        rel = cls.get("relation")  # a list or dict here would raise TypeError in the frozenset lookup
        if isinstance(rel, str) and rel in _CORRECTION_LABELS and type(conf) in (int, float) and 0.0 <= conf <= 1.0:
            return cls  # type(): a bool or a numeric string is not a number here
        self._log_verdict(path, cls, "malformed")
        return None

    def _compare(self, old: HasInterval, new: HasInterval, old_text: str | None, new_text: str | None) -> str:
        """``compare_assertions`` with exact-day dates on, else "confirm" (no objection, main's behaviour)."""
        return compare_assertions(old, new, old_text or "", new_text or "") if self._exact_days_on() else "confirm"

    async def _resolve_adjudicated(self, relation: str, old: Fact, new: Fact, session: AsyncSession) -> Fact | None:
        """A judged UPDATE or CONTRADICTION between two spans with different starts. Never replaces: returns None.

        A CONTRADICTION is not evidence of a corrected start (incompatible claims need no retraction, so
        statement order alone would retire a real move): both stay, flagged. Only a validated CORRECTION
        (``_apply_correction``) replaces. An UPDATE is a move: both stay. Under S the earlier start is closed the
        day before the later one (never widened), and a move arriving in the middle also closes the rows its
        successor already superseded.
        """
        if relation == "CONTRADICTION":
            await self._flag_contradiction_pair(old, new, session)
            return None
        if not self._temporal_supersession_on():
            return None
        earlier, later = (old, new) if old.valid_from < new.valid_from else (new, old)
        end = close_before(later.valid_from)
        if earlier.valid_to is None or end < earlier.valid_to:
            earlier.valid_to = end
        if earlier is new:
            # The successor's inactive predecessors that started before the middle move and run past its start.
            await session.execute(
                update(Fact)
                .where(
                    Fact.agent_id == self.agent_id,
                    Fact.superseded_by == old.id,
                    Fact.valid_from < new.valid_from,
                    or_(Fact.valid_to.is_(None), Fact.valid_to >= new.valid_from),
                )
                .values(valid_to=close_before(new.valid_from))
                .execution_options(synchronize_session="fetch")
            )
        return None

    @staticmethod
    def _correction_ok(cls: dict, old: Fact, new: Fact) -> bool:
        """A CORRECTION verdict that ``new`` is current, at a confidence in [0.8, 1] (never NaN), on ``old``'s claim
        (the same slot, or the same subject when the two rows do not carry different full keys), whose new text
        retracts ``old``'s claim itself (``_BOUND_RETRACTION``: "not June 9", "instead of Lima") and names ``new``'s
        different value.

        The new text must restate the old claim: a date must be each row's own start, the new text must retract the
        old day and write the new day in that same clause (one naming the old claim's value or verb, when the new
        text names either anywhere), any year it writes must be one of the two starts' years,
        and a year written beside the old or the new day must be that row's own (one month and day in two years is
        told apart by those years); any other value must be words of both texts, replaced by words only ``new``
        says. Anything else is unsure, and the caller keeps both."""
        try:
            conf = float(cls.get("confidence", 0.0))
        except (TypeError, ValueError):
            return False
        said = str(cls.get("corrected_claim") or "").strip().casefold()
        to = str(cls.get("corrected_to") or "").strip().casefold()
        old_text, new_text = (old.content or "").casefold(), (new.content or "").casefold()
        slot, new_slot = (old.subject_key, old.attribute_key), (new.subject_key, new.attribute_key)
        same_claim = (all(slot) and slot == new_slot) or bool(
            old.subject and old.subject.casefold() == (new.subject or "").casefold()
        )
        if (
            cls.get("relation") != "CORRECTION"
            or cls.get("current_fact") != "new"
            or not 0.8 <= conf <= 1.0  # False for NaN
            or not said
            or not to
            or said == to
            or not same_claim
            or (all(slot) and all(new_slot) and slot != new_slot)  # a shared subject never overrides two keys
        ):
            return False
        was, now = as_date(said), as_date(to)
        if was is not None or now is not None:  # the new text must retract the old day ("..., not June 9")
            start = period(old).valid_from
            if None in (was, now, start) or was != start or now != period(new).valid_from or now == was:
                return False
            text = new.content or ""
            # One month and day in two years: each mention belongs to the row whose year is written beside it.
            same_day = (was.month, was.day) == (now.month, now.day)
            olds = [(i, y) for i, y in day_mentions(text, was) if not same_day or y == was.year]
            news = [(i, y) for i, y in day_mentions(text, now) if not same_day or y == now.year]
            both = {_clause_at(text, i) for i, _ in olds if _retracts_at(text, [i])}
            both &= {_clause_at(text, i) for i, _ in news}  # the new day written in the retraction's clause
            # When the new text names the old claim's value or verb, that clause must be one that names it.
            marks = claim_marks(old.content or "")
            named = {k for k, c in enumerate(_CLAUSE_BREAK.split(text)) if claim_marks(c) & marks}
            return (
                bool(both)
                and (not named or bool(both & named))
                and all(y in (None, was.year) for _, y in olds)
                and all(y in (None, now.year) for _, y in news)
                and {int(y) for y in _WRITTEN_YEAR.findall(new_text)} <= {was.year, now.year}
            )
        return (
            said in old_text
            and to in new_text
            and to not in old_text
            and _retracts_at(new_text, [m.start() for m in re.finditer(re.escape(said), new_text)])
        )

    async def _apply_correction(
        self, cls: dict, old: Fact, new: Fact, session: AsyncSession, judged: str | None = None
    ) -> bool | None:
        """A CORRECTION verdict (switch on): ``new`` replaces ``old`` with lineage and no end stamped when the
        verdict validates and ``new`` is the later statement. Anything else keeps both, flagged. True if replaced.

        ``judged``: the pair's ``_deferred_key`` in judging order, read before the judgment: a pair no longer as
        judged (``_unchanged``) abstains (None, nothing flagged). The deferred retry, which locks and checks its rows
        itself, passes none."""
        if judged is not None and not await self._unchanged(old, new, judged, session):
            return None
        if (
            self._correction_ok(cls, old, new)
            and not await self._start_shared(old, new, session)
            and self._pick_contradiction_winner(old, new) is new
            and await self.apply_supersession(new.id, old.id, session, close=False, corrected=True)
        ):
            return True
        await self._flag_contradiction_pair(old, new, session)
        return False

    async def _unchanged(self, old: Fact | None, new: Fact | None, before: str, session: AsyncSession) -> bool:
        """Exact-day dates, after a judgment that may retire, close or flag a row (Codex round-5 answers, item 2): the
        pair is still as ``before`` (its ``_deferred_key`` in judging order, read before the judgment) describes it.
        Both start days are tried (a write may hold its own insert's day, so out of order) and both rows locked and
        read fresh, in place. False, logged, when a row is gone, retired or changed, or a day is held (the pair is
        then deferred to the retry when its later statement retracts something, else left unjudged). A lock timeout
        or deadlock undoes only this check, in its savepoint: False, so the caller's new fact is kept."""
        if old is None or new is None:
            return False
        ids = (old.id, new.id)
        try:
            async with session.begin_nested():
                if not await self._lock_days(session, old, new, wait=False):
                    logger.info("Judged pair %s, %s: a start day is held, deferred or discarded", *ids)
                    if old is not new:  # one row rechecked (a band dupe) is no pair to defer
                        await self._defer_correction(old, new, session)
                    return False
                rows = await self._lock_pair(session, *ids)
                fresh = [rows.get(old.id), rows.get(new.id)]  # ``old`` and ``new`` themselves, refreshed in place
                gone = any(f is None or f.active is False or f.superseded_by is not None for f in fresh)
                if gone or self._deferred_key(old, new) != before:
                    logger.info("Judged pair %s, %s: a row changed during the judgment, nothing applied", *ids)
                    return False
                return True
        except Exception:
            logger.warning("Judged pair %s, %s: the recheck failed, nothing applied", *ids, exc_info=True)
            for f, fid in zip((old, new) if old is not new else (old,), ids):
                try:
                    await session.refresh(f)
                except Exception:  # the savepoint may have expired it; a failed refresh must not cost the fact
                    logger.warning("Refresh of %s after a failed recheck failed", fid, exc_info=True)
            return False

    async def _still_dupe(
        self, dupe: Fact, input: FactInput, session: AsyncSession, coexist_ids: list[UUID], period_ids: list[UUID]
    ) -> bool:
        """Exact-day dates, before a confirmation folds ``input`` into ``dupe`` (Codex round-7 answers, item 1): the
        input's day, then the row, locked and read fresh, as the date copy does, and dedup's rules rerun on it. False
        when the row is gone, retired, has other words or subject, or another write dated it since the dedup read so
        that it no longer confirms ``input`` (a June 9 copy beside a June 10 restatement): its locks are undone (a
        savepoint), its id kept out of novelty (``coexist_ids``, ``period_ids`` when the texts name other periods)
        and the input is stored as its own claim. A failed check (a lock timeout) keeps the input too, and leaves the
        row to no resolver (``period_ids``)."""
        dupe_id, was = dupe.id, (dupe.content, dupe.subject)
        check = await session.begin_nested()
        try:
            await self._lock_days(session, input)
            fresh = (await self._lock_pair(session, dupe_id)).get(dupe_id)
            periods = fresh is not None and self.periods_differ(fresh.content, input.content, fresh, input)
            ok = (
                fresh is not None
                and fresh.active is not False
                and fresh.superseded_by is None
                and (fresh.content, fresh.subject) == was
                and not periods
                and not (input.event_date and fresh.event_date and input.event_date != fresh.event_date)  # F075
                and not ((is_span(fresh) or is_span(input)) and interval_relation(fresh, input) == "coexist")
                and (
                    self._compare(fresh, input, fresh.content, input.content) == "confirm"
                    or restates(fresh, input, fresh.content, input.content)
                )
            )
            if ok:
                await check.commit()
                return True
            await check.rollback()
            logger.info("Dupe %s changed since the dedup read: the input is kept as its own claim", dupe_id)
        except Exception:
            logger.warning("Dedup recheck of %s failed: the input is kept as its own claim", dupe_id, exc_info=True)
            await check.rollback()
            try:
                await session.refresh(dupe)
            except Exception:  # the savepoint may have expired it; a failed refresh must not cost the fact
                logger.warning("Refresh of %s after a failed dedup recheck failed", dupe_id, exc_info=True)
            periods = True  # a row it could not read is judged by no resolver either
        coexist_ids.append(dupe_id)
        if periods:
            period_ids.append(dupe_id)
        return False

    async def _start_shared(self, old: Fact, new: Fact, session: AsyncSession) -> bool:
        """Another active row of ``old``'s claim (its subject or slot) starts on ``old``'s day: a correction naming
        that day does not say which row it means, so it replaces none."""
        start = period(old).valid_from
        claim = [func.lower(Fact.subject) == old.subject.lower()] if old.subject else []
        if old.subject_key and old.attribute_key:
            claim.append(and_(Fact.subject_key == old.subject_key, Fact.attribute_key == old.attribute_key))
        if start is None or not claim:
            return False
        twin = await session.scalar(
            select(Fact.id)
            .where(
                Fact.agent_id == self.agent_id,
                Fact.active == True,  # noqa: E712
                Fact.id.notin_([old.id, new.id]),
                func.coalesce(Fact.valid_from, Fact.event_date) == start,
                or_(*claim),
            )
            .limit(1)
        )
        if twin is not None:
            logger.warning("Correction %s names %s, the start of more than one row: nothing replaced", new.id, start)
        return twin is not None

    def _corrects_a_point(self, old: HasInterval, new: HasInterval, new_text: str | None) -> bool:
        """An old one-day event and a new span whose text names that day again: the only point/span pair judged,
        and only a validated CORRECTION acts on it (a visit beside a state is otherwise never judged)."""
        if not self._exact_days_on():  # switch off: read nothing from the rows
            return False
        day = period(old).valid_from
        return (
            day is not None
            and period(old).valid_to == day
            and is_span(new)
            and names_day(new_text or "", day)
        )

    async def record_start_evidence(
        self, episode_id: UUID, entries: list[str], session: AsyncSession | None = None
    ) -> None:
        """Exact-day dates, an episode's end, while each message's role is known: ``entries`` are the transcript's
        messages ("User: ...", "Assistant: ..."), which the episode stores joined by blank lines. Each sentence of a
        user message that may correct a move's start (``_users_move``) becomes one ``start_evidence`` event: the
        episode, the message and sentence index, its span in the stored transcript, its digest and the whole
        transcript's. Each that states the user's own home with a day becomes a ``move_assertion`` event the same way.
        Never its text, never the assistant's words. Events are never deleted: a second end of the same episode
        appends its own, one end at a time (an episode lock), and the read keeps only the current transcript's."""
        if not self._exact_days_on():
            return
        # The whole stored transcript's digest too: a span digest alone misses a role changed at the same offsets.
        whole = hashlib.sha256("\n\n".join(entries).encode()).hexdigest()
        rows, at = [], 0
        for n, entry in enumerate(entries):
            ends = [m.span() for m in _SENTENCE_END.finditer(entry)] + [(len(entry), len(entry))]
            starts = [len("User: ")] + [e for _s, e in ends[:-1]]
            for k, (start, (end, _e)) in enumerate(zip(starts, ends, strict=True)):
                if not entry.startswith("User: "):
                    continue
                hedged = k > 0 and _HEARSAY.search(entry[starts[k - 1] : ends[k - 1][0]])  # "Not sure. I moved ..."
                sentence = entry[start:end]
                digest = hashlib.sha256(sentence.encode()).hexdigest()
                row = {"episode_id": str(episode_id), "turn": n, "part": k, "start": at + start, "end": at + end}
                row |= {"digest": digest, "transcript": whole}
                if not hedged and _users_move(sentence):
                    rows.append((_START_EVIDENCE_EVENT, row))
                if _said_home(sentence) is not None and any(named_days(sentence)):
                    rows.append((_MOVE_ASSERTION_EVENT, row))
            at += len(entry) + len("\n\n")
        if session is None:
            async with self.db.session() as session:
                await self.record_start_evidence(episode_id, entries, session)
                await session.commit()
            return
        # Competing ends of one episode append one after the other.
        await self._lock_agent(session)  # before the episode's lock, as every writer of the agent
        key = f"start-evidence:{self.agent_id}:{episode_id}"
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": key})
        for kind, row in rows:
            await self._emit_event(session, kind, row)

    async def _user_turns(self, fact: Fact, session: AsyncSession) -> list[str] | None:
        """The user's sentences of ``fact``'s source episode that may correct a move's start, in the order said: each
        ``start_evidence`` span of the episode's current transcript (an earlier end's events carry another transcript
        digest and are all ignored), each sentence once, kept only while its digest still matches. None when there
        is none (an episode before the switch, another route, no such sentence, a transcript missing or changed
        since), or when an event of this transcript has places that are not whole numbers inside it."""
        if fact.source_episode_id is None:
            return None
        return await self._pointers(fact.source_episode_id, _START_EVIDENCE_EVENT, session)

    async def _pointers(self, episode_id: UUID, kind: str, session: AsyncSession) -> list[str] | None:
        """``_user_turns`` for the ``kind`` events of ``episode_id``."""
        found = list(
            await session.scalars(
                select(Event.data).where(
                    Event.agent_id == self.agent_id,
                    Event.event_type == kind,
                    Event.data["episode_id"].astext == str(episode_id),
                )
            )
        )
        transcript = found and await session.scalar(
            select(Episode.transcript).where(Episode.id == episode_id, Episode.agent_id == self.agent_id)
        )
        if not transcript:
            return None
        whole = hashlib.sha256(transcript.encode()).hexdigest()
        places = ("turn", "part", "start", "end")

        current = [d for d in found if isinstance(d, dict) and d.get("transcript") == whole]

        def placed(d: dict) -> bool:  # whole non-negative places inside the transcript
            whole_places = all(type(d.get(k)) is int and d[k] >= 0 for k in places)
            return whole_places and d["start"] <= d["end"] <= len(transcript)

        if not all(map(placed, current)):  # an event of this transcript with broken places: not trusted at all
            return None
        spans = {tuple(d[k] for k in places): d for d in current}  # a re-end appends the same sentences again
        said = []
        for d in (spans[p] for p in sorted(spans)):
            text_at = transcript[d["start"] : d["end"]]
            if text_at and hashlib.sha256(text_at.encode()).hexdigest() == d.get("digest"):
                said.append(text_at)
        return list(dict.fromkeys(said)) or None

    @staticmethod
    def _retracts_start(said: str, state: Fact, corrector: Fact) -> bool:
        """The clause of ``said`` that retracts ``state``'s start ("..., not April 14") is the user's own move to the
        rows' place on ``corrector``'s day, and nothing else (Codex round-3 answers item 2, round-4 answers item 2,
        round-5 answers item 3). The whole sentence: no hearsay or hedge ("I think", "she said", "not sure") and no
        quotation. The clause: names ``corrector``'s day unretracted, no visit, and from its first "I" on states the
        user's own home (``_RESIDENCE``) and names exactly the values both rows carry ("Valencia"; another place or
        person abstains). Both rows: open with the user's own home in that same place, named, no visit; a one-day
        corrector says the move itself ("moved to"). No two different full keys."""
        slots = [(f.subject_key, f.attribute_key) for f in (state, corrector)]
        gone = [i for i, _ in day_mentions(said, state.valid_from) if _retracts_at(said, [i])]
        if not gone or (all(slots[0]) and all(slots[1]) and slots[0] != slots[1]):
            return False
        if _HEARSAY.search(said) or _QUOTED.search(said):  # the whole sentence: "Not sure, but I ...", quotes
            return False
        clause = _clause_of(said, gone[0])
        found = _said_home(clause)
        values = claim_marks(state.content or "") - {"~", "user"}  # the actor is checked below
        rows = (state.content or "", corrector.content or "")
        if found is None:
            return False
        at, said_home = found
        homes = [said_home, *map(_home_of, rows)]
        said_values = {m for m in claim_marks(clause[at:]) if m != "~" and not _FIRST_PERSON_WORD.fullmatch(m)}
        # The state and the corrector, which becomes the active claim, name the place (Codex round-5 answers, item 3:
        # never "The user moved on April 9"); the clause names it too, or no place at all ("I moved on ..."). A
        # one-day corrector naming no place, the clause saying the move, gets a successor that names the state's
        # place (round-7 answers, Q1(b): ``_successor_text``) and stays as written.
        return (
            any(not _retracts_at(clause, [i]) for i, _ in day_mentions(clause, corrector.valid_from))
            and None not in homes
            and (homes[2][0] is not None or (corrector.valid_to is not None and homes[2][1] and said_home[1]))
            and {h[0] for h in homes} - {None} == {homes[1][0]}  # the state's place, so never None
            and not _VISIT_VERB.search(clause)
            and bool(values)
            and said_values in (values, set())
            and claim_marks(rows[1]) - {"~", "user"} in (values, set())
            and not any(_VISIT_VERB.search(r) for r in rows)
            and (corrector.valid_to is None or homes[2][1])
        )

    def _live_rows(self, *not_ids: UUID) -> list:
        """Active rows of this agent a start correction may involve: never an exemplar or an outside report."""
        return [
            Fact.agent_id == self.agent_id,
            Fact.active == True,  # noqa: E712
            Fact.superseded_by.is_(None),
            Fact.source.is_distinct_from("exemplar_extractor"),
            Fact.source.is_distinct_from(OUTSIDE_REPORT_SOURCE),  # stored beside what is known, never instead of it
            Fact.id.notin_(not_ids),
        ]

    async def _corrected_by(self, corrector: Fact, session: AsyncSession) -> tuple[Fact, Fact, str] | None:
        """The open state whose start a user turn of ``corrector``'s episode retracts, in the turn that names
        ``corrector``'s day: (state, corrector, turn). Abstains (None) unless exactly one active open state starts on
        a retracted day, it is ``corrector``'s claim (``_retracts_start``), and no other row carries the corrected day
        for that claim (two targets)."""
        turns = await self._user_turns(corrector, session)
        if turns is None:
            logger.debug("Start correction: no source transcript for %s, nothing judged", corrector.id)
            return None
        turns = [t for t in turns if _RETRACTION.search(t) and names_day(t, corrector.valid_from)]
        isos: set[date] = set()
        month_days: set[str] = set()
        for t in turns:
            found, mds = named_days(t)
            isos, month_days = isos | found, month_days | mds
        if not isos and not month_days:
            return None
        rows = list(
            await session.scalars(
                select(Fact)
                .where(
                    *self._live_rows(corrector.id),
                    Fact.valid_to.is_(None),
                    Fact.valid_from != corrector.valid_from,
                    or_(Fact.valid_from.in_(isos), func.to_char(Fact.valid_from, "MM-DD").in_(month_days)),
                )
                .limit(10)
            )
        )
        if len(rows) == 10:  # a second matching state may lie past the limit: never call one unique
            return None
        # Only the states the turn's move matches count (Codex round-5 answers, fx-id-4): a job starting on the
        # retracted day is no second target.
        retracted = {
            s.id: (s, t)
            for s in rows
            for t in reversed(turns)
            if _retracts_at(t, [i for i, _ in day_mentions(t, s.valid_from)]) and self._retracts_start(t, s, corrector)
        }
        if len(retracted) != 1:
            if retracted:
                logger.info(
                    "Start correction %s: %d matching open states start on a retracted day, none judged",
                    corrector.id,
                    len(retracted),
                )
            return None
        ((state, said),) = retracted.values()
        slots = [(f.subject_key, f.attribute_key) for f in (state, corrector)]
        if (
            corrector.valid_to is None
            and (
                (bool(state.subject) and state.subject.casefold() == (corrector.subject or "").casefold())
                or (all(slots[0]) and slots[0] == slots[1])
            )
            and _retracts_at(
                corrector.content or "", [i for i, _ in day_mentions(corrector.content or "", state.valid_from)]
            )
        ):
            return None  # two states of one claim whose stored text retracts: the existing paths judge them
        twins = await session.scalars(
            select(Fact).where(
                *self._live_rows(corrector.id, state.id),
                Fact.valid_from == corrector.valid_from,
                or_(Fact.valid_to.is_(None), Fact.valid_to == Fact.valid_from),
            )
        )
        if any(self._retracts_start(said, state, twin) for twin in twins):
            logger.info("Start correction %s: another row carries the corrected day, none judged", corrector.id)
            return None
        if self._successor_text(state, corrector):  # Q1(b): nothing names the place, so another home starting on
            # a retracted day in another year, open or closed, is another target (round-7 answers, Q1)
            others = await session.scalars(
                select(Fact.content).where(
                    *self._live_rows(corrector.id, state.id),
                    Fact.valid_from != state.valid_from,
                    or_(Fact.valid_from.in_(isos), func.to_char(Fact.valid_from, "MM-DD").in_(month_days)),
                )
            )
            if any(_home_of(c or "") for c in others):
                logger.info("Start correction %s: another home starts on a retracted day, none judged", corrector.id)
                return None
        return state, corrector, said

    async def _start_pair(self, new: Fact, session: AsyncSession) -> tuple[Fact, Fact, str] | None:
        """Exact-day dates (Codex round-2 answers, item 5): the one (wrong state, corrector, user turn) ``new`` takes
        part in, in either ingestion order, else None. A corrector is a one-day event or an open state (the summary
        may store "I actually moved to Valencia on April 9, not April 14" either way, without the "not ..."); the wrong
        state is open. ``new`` as a corrector looks up the state its user turn retracts; ``new`` as an open state also
        reads the 5 nearest possible correctors for one whose user turn retracts its start.
        shortcut: only the 5 nearest by embedding are read for a correction stored first; widen if one is missed."""
        if new.valid_from is None or new.active is False or new.superseded_by is not None:
            return None
        pairs = []
        if new.valid_to is None or new.valid_to == new.valid_from:
            pairs.append(await self._corrected_by(new, session))
        live = await vector_slot(session, self.agent_id)
        if not live.watching and new.valid_to is None and live.value(new) is not None:
            near = await session.scalars(
                select(Fact)
                .where(
                    *self._live_rows(new.id),
                    or_(Fact.valid_to.is_(None), Fact.valid_to == Fact.valid_from),
                    Fact.valid_from != new.valid_from,
                )
                .order_by(live.orm(Fact).cosine_distance(live.value(new)))
                .limit(5)
            )
            for corrector in near:
                found = await self._corrected_by(corrector, session)
                pairs.append(found if found and found[0].id == new.id else None)
        pairs = [p for p in pairs if p]
        if len(pairs) != 1:
            if pairs:
                logger.info("Start correction for %s: more than one candidate pair, none judged", new.id)
            return None
        return pairs[0]

    async def _lock_agent(self, session: AsyncSession) -> None:
        """Exact-day dates (Codex round-8 answers, item 2): one transaction advisory lock per agent, held through
        commit, which every writer of the agent's facts (learn, confirm, supersede, contradict, deactivate, the
        keyed sweep, the deferred retry, start evidence) takes before any other lock. The writers run one at a time:
        two transactions taking day locks in opposite orders deadlocked. A waiting write waits, never fails on the
        lock timeout, as the day locks. Taken again by a transaction that holds it, it returns at once. Off: nothing."""
        if not self._exact_days_on():
            return
        lifted = bool(getattr(self.db, "lock_timeout_seconds", 0))
        if lifted:
            await session.execute(text("SET LOCAL lock_timeout = 0"))
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"fact-agent:{self.agent_id}"}
        )
        if lifted:
            await session.execute(text("SET LOCAL lock_timeout = DEFAULT"))

    async def _lock_days(self, session: AsyncSession, *facts: Fact | None, wait: bool = True) -> bool:
        """Exact-day dates: a transaction advisory lock per (agent, start day) of ``facts``, in sorted order. Dated
        inserts (``_learn``) and corrections take them before their final check, so a correction's check sees a twin
        written on its day, or the twin waits until the correction commits. ``wait=False`` (a transaction that may
        already hold its own insert's day, so out of order) only tries, and returns False when a day is held."""
        await self._lock_agent(session)
        days = sorted({d for f in facts if f is not None and (d := period(f).valid_from) is not None})
        fn = "pg_advisory_xact_lock" if wait else "pg_try_advisory_xact_lock"
        lifted = wait and bool(days) and bool(getattr(self.db, "lock_timeout_seconds", 0))
        if lifted:  # as the same-content lock in ``_learn``: a waiting write waits, never fails on the timeout
            await session.execute(text("SET LOCAL lock_timeout = 0"))
        for day in days:
            got = await session.scalar(
                text(f"SELECT {fn}(hashtextextended(:k, 0))"), {"k": f"fact-day:{self.agent_id}:{day}"}
            )
            if got is False:
                return False
        if lifted:
            await session.execute(text("SET LOCAL lock_timeout = DEFAULT"))
        return True

    async def _lock_pair(self, session: AsyncSession, *ids: UUID) -> dict[UUID, Fact]:
        """``ids``' rows of this agent locked in id order and read fresh (their ORM copies refreshed)."""
        await self._lock_agent(session)
        locked = await session.execute(
            select(Fact)
            .where(Fact.agent_id == self.agent_id, Fact.id.in_(ids))
            .order_by(Fact.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return {f.id: f for f in locked.scalars()}

    async def _live_target(self, fact_id: UUID, session: AsyncSession) -> Fact:
        """Exact-day dates (Codex round-9 answers, item 2): the row a supersede or contradiction acts on, locked and
        read fresh under the agent's lock before anything is written. A row gone, retired or superseded since the
        caller read it raises ``StaleFactError`` (a stale edit: 409 at REST)."""
        fact = (await self._lock_pair(session, fact_id)).get(fact_id)
        if fact is None or fact.active is False or fact.superseded_by is not None:
            raise StaleFactError(f"Fact {fact_id} is no longer current")
        return fact

    def _start_key(self, state: Fact, corrector: Fact, said: str, points: list[Fact] | tuple = ()) -> str:
        """A start correction's deferred record key: its own kind (a done record of one kind never ends the other),
        both rows (``_deferred_key``), the user's turn it rests on and the duplicate move points it retires too
        (``_start_group``; none leaves the key as before)."""
        rest = (self._deferred_key(state, corrector), said, *(self._deferred_key(state, p) for p in points))
        return "start:" + hashlib.sha256(repr(rest).encode()).hexdigest()

    async def _one_assertion(self, state: Fact, session: AsyncSession) -> bool:
        """``state``'s episode recorded exactly one user sentence stating the user's home on its start day
        (``move_assertion``), unhedged, unquoted and naming the state's place: the rows of that episode on that day
        are one assertion."""
        said = await self._pointers(state.source_episode_id, _MOVE_ASSERTION_EVENT, session) or []
        day, place = state.valid_from, (_home_of(state.content or "") or (None,))[0]
        on_day = [t for t in said if any(y in (None, day.year) for _i, y in day_mentions(t, day))]
        return (
            len(on_day) == 1
            and not _HEARSAY.search(on_day[0])
            and not _QUOTED.search(on_day[0])
            and (_said_home(on_day[0]) or (0, (None,)))[1][0] == place
        )

    async def _duplicate_move(self, state: Fact, point: Fact, session: AsyncSession) -> bool:
        """Codex round-7 answers, Q2: ``point`` is the same user's move to ``state``'s place on its start day, or
        ``state``'s home stored again open from that day (round-7 review, item 3: its extraction run again), from
        the same episode and assertion (``_one_assertion``), with compatible keys: one claim stored twice. An open
        restatement names the same place in either wording ("moved to" or "lives in", round-8 review, item 3)."""
        slots = [(f.subject_key, f.attribute_key) for f in (state, point)]
        day, place = state.valid_from, (_home_of(state.content or "") or (None,))[0]
        span, home = (period(point).valid_from, period(point).valid_to), _home_of(point.content or "")
        return (
            state.source_episode_id is not None
            and point.source_episode_id == state.source_episode_id
            and (
                (span, home) == ((day, day), (place, True))
                or (span == (day, None) and place and (home or (None,))[0] == place)
            )
            and not _VISIT_VERB.search(point.content or "")
            and not (all(slots[0]) and all(slots[1]) and slots[0] != slots[1])
            and await self._one_assertion(state, session)
        )

    async def _start_group(self, state: Fact, corrector: Fact, session: AsyncSession) -> list[Fact] | None:
        """The other active rows starting on ``state``'s day that state the user's home: none ([]), or one proven
        duplicate move point (``_duplicate_move``), retired with the state ([point]); anything else is another
        target (another home, an unproven or second move) and blocks the correction (None). A visit, a job or the
        furniture that day states no home and stays."""
        rows = await session.scalars(
            select(Fact)
            .where(
                *self._live_rows(state.id, corrector.id),
                func.coalesce(Fact.valid_from, Fact.event_date) == state.valid_from,
            )
            .execution_options(populate_existing=True)
        )
        homes = [r for r in rows if _home_of(r.content or "") is not None]
        joined = [r for r in homes if await self._duplicate_move(state, r, session)]
        if len(homes) > 1 or joined != homes:
            logger.info("Start correction %s: another home starts on %s, none judged", corrector.id, state.valid_from)
            return None
        return joined

    @staticmethod
    def _successor_text(state: Fact, corrector: Fact) -> str | None:
        """Codex round-7 answers, Q1(b): the open successor a one-day corrector naming no place gets, "The user has
        lived in Porto since March 9, 2026.": the user as actor, the state's place, the corrector's day. None when
        the corrector names a place (it becomes the corrected state itself) or no such text reads back as that home."""
        if (_home_of(corrector.content or "") or ("",))[0] is not None or corrector.valid_from is None:
            return None
        place, day = _home_place(state.content or ""), corrector.valid_from
        line = f"The user has lived in {place} since {calendar.month_name[day.month]} {day.day}, {day.year}."
        return line if place and _home_of(line) == (place.casefold(), False) else None

    @staticmethod
    def _start_judged(corrector: Fact, said: str) -> str:
        """What the judge reads as NEW for a start correction: the replacement row and the user's turn behind it."""
        return f'{corrector.content}\nThe user said: "{said}"'

    async def _start_evidence(
        self, key: str, state: Fact | None, corrector: Fact | None, session: AsyncSession
    ) -> str | None:
        """The user's turn a deferred start correction still rests on, else None: the lookup (``_start_pair``) run
        again on the rows as they are now finds the same two rows on the same turn (``_start_key``: rows and turn
        unchanged), and statement order still says the corrector came later."""
        found = await self._start_pair(corrector, session) if state is not None and corrector is not None else None
        if found is None or (found[0].id, found[1].id) != (state.id, corrector.id):
            return None
        if self._pick_contradiction_winner(state, corrector) is not corrector:
            return None
        points = await self._start_group(state, corrector, session)
        return found[2] if points is not None and self._start_key(state, corrector, found[2], points) == key else None

    async def _correct_start(self, new: Fact, session: AsyncSession) -> list[UUID] | None:
        """Exact-day dates, write: judge the start correction ``new`` takes part in (``_start_pair``). Statement order
        must say the corrector came later, else both stay, flagged, unjudged. A spent budget or no reply records it
        for the deferred retry (``retry_deferred_corrections``, kind "start"); a judgment goes to
        ``_apply_start_correction``. A visit, which retracts nothing, is never judged. Another home on the state's
        day blocks it unjudged (``_start_group``). Returns the rows of the group the gate matched (whatever came of
        it: the pair, a duplicate move point, the successor), which no later path of this learn judges, else None;
        a row with no pair of its own that restates its episode's home may join its state's (``_join_late_point``)."""
        found = await self._start_pair(new, session)
        if found is None:
            return await self._join_late_point(new, session)
        state, corrector, said = found
        group = [state.id, corrector.id]  # what no later path of this learn judges
        if self._pick_contradiction_winner(state, corrector) is not corrector:
            await self._flag_contradiction_pair(state, corrector, session)  # no reliable order: both stay, flagged
            return group
        points = await self._start_group(state, corrector, session)
        if self._llm is None or points is None:
            return group + [p.id for p in points or []]
        group += [p.id for p in points]
        cls = vector = None
        key = self._start_key(state, corrector, said, points)  # what the judgment rests on, taken before it
        if self._key_budget_ok():
            judged = await self._classify_fact_pair(state.content, self._start_judged(corrector, said))
            cls = self._judged("start_correction", judged)
        if cls and self._successor_text(state, corrector):  # Q1(b): embedded before any lock, or deferred
            cls = cls if (vector := await self._successor_vector(state, corrector)) is not None else None
        # The rows as they are after the judgment (Codex round-4 answers, item 2): both days and every row locked,
        # the rows read fresh and the lookup run again; a row edited or a twin written meanwhile abstains. A day
        # another writer holds defers it to the retry, which locks from a fresh transaction.
        if not cls or not await self._lock_days(session, state, corrector, wait=False):
            data = {"key": key, "old_id": str(state.id), "new_id": str(corrector.id)}
            await self._emit_event(session, _CORRECTION_DEFER_EVENT, {**data, "kind": "start"})
            return group
        await self._lock_pair(session, *group)
        said = await self._start_evidence(key, state, corrector, session)
        if said is None:
            logger.info("Start correction %s: its rows changed during the judgment, nothing applied", corrector.id)
            self._log_verdict("start_correction", cls, "discarded")
            return group
        action = await self._apply_start_correction(cls, state, corrector, said, session, vector)
        self._log_verdict("start_correction", cls, action)
        return group + ([state.superseded_by] if action == "superseded" else [])

    @staticmethod
    def _said_day(said: str, judged: date | None, stored: date) -> bool:
        """The judge's day is the stored one; where the user named it only without a year ("April 9"), its month and
        day are (the year is the stored row's, never the judge's guess)."""
        if judged is None or judged == stored:
            return judged is not None
        years = {year for _i, year in day_mentions(said, stored)}
        return years == {None} and (judged.month, judged.day) == (stored.month, stored.day)

    async def _successor_vector(self, state: Fact, corrector: Fact) -> list[float] | None:
        """The embedding of ``_successor_text``, taken before any lock; None (no text, no embedder, a failed call)
        defers the correction, never a successor without one."""
        line = self._successor_text(state, corrector)
        if line is None or not self.embeddings:
            return None
        try:
            return await self.embeddings.embed(line)
        except Exception:
            logger.warning("Start correction %s: the successor's embedding failed", corrector.id, exc_info=True)
            return None

    async def _start_corrected(self, state: Fact, session: AsyncSession) -> bool:
        """``state`` was retired by a start correction into the row it still points to (``start_corrected``)."""
        found = await session.scalar(
            select(Event.id)
            .where(
                Event.agent_id == self.agent_id,
                Event.event_type == _START_CORRECTED_EVENT,
                Event.data["state_id"].astext == str(state.id),
                Event.data["successor_id"].astext == str(state.superseded_by),
            )
            .limit(1)
        )
        return found is not None

    async def _join_late_point(self, new: Fact, session: AsyncSession, retry: bool = False) -> list[UUID] | None:
        """Codex round-7 answers, Q2, and round-7 review, item 3: ``new`` restates its episode's home after the home's
        own row was stored: a one-day move (backfill order), or the open home stored again (the episode's extraction
        run again; a new session saying it is a new assertion and stays). Its state is the one open row of that
        episode and day naming the same home with a compatible slot, still live or retired by a start correction
        (``start_corrected``): a job that day is none, and two such rows block. A live state runs its start
        correction again (for a move only), now with the point in its group; a corrected one takes ``new`` into the
        same row, with no second judgment, when it is the proven duplicate (``_start_group`` finds only it), all rows
        locked and read fresh. Such a join that does not complete is recorded (kind "join") for
        ``retry_deferred_corrections``, which runs it again with ``retry`` (it waits for the day, records nothing
        more). Returns the rows no later path of this learn judges, else None."""
        home, day, end = _home_of(new.content or ""), period(new).valid_from, period(new).valid_to
        move = bool(home and home[1] and end == day)
        if not home or not home[0] or day is None or new.source_episode_id is None or not (move or end is None):
            return None
        rows = await session.scalars(
            select(Fact).where(
                Fact.agent_id == self.agent_id,
                Fact.source_episode_id == new.source_episode_id,
                Fact.valid_from == day,
                Fact.valid_to.is_(None),
                Fact.id != new.id,
            )
        )
        slot = (new.subject_key, new.attribute_key)
        states = []
        for row in rows:
            keys = (row.subject_key, row.attribute_key)
            if (_home_of(row.content or "") or (None,))[0] != home[0] or (all(keys) and all(slot) and keys != slot):
                continue
            if (row.active is not False and row.superseded_by is None) or await self._start_corrected(row, session):
                states.append(row)
        if len(states) != 1:
            return None
        (state,) = states
        if state.active is not False and state.superseded_by is None:
            return await self._correct_start(state, session) if move and not retry else None
        winner, key = state.superseded_by, "join:" + self._deferred_key(state, new)
        if await self._lock_days(session, state, wait=retry):
            locked = await self._lock_pair(session, state.id, winner, new.id)
            old, successor, late = locked.get(state.id), locked.get(winner), locked.get(new.id)
            if (
                None not in (old, successor, late)
                and old.superseded_by == winner
                and all(f.active is not False and f.superseded_by is None for f in (successor, late))
                and await self._start_group(old, successor, session) == [late]
            ):
                if await self.apply_supersession(winner, late.id, session, close=False, corrected=True):
                    logger.info("Start correction: the duplicate %s joins %s", late.id, winner)
                    return [old.id, winner]
        if not retry:  # another home that day, a day held, a refused supersession: tried again at sleep
            data = {"key": key, "old_id": str(state.id), "new_id": str(new.id), "kind": "join"}
            await self._emit_event(session, _CORRECTION_DEFER_EVENT, data)
        return None

    async def _start_successor(self, session, state: Fact, corrector: Fact, line: str, vector: list[float]) -> Fact:
        """Q1(b): the derived open successor: ``line`` and its embedding, the corrector's day, episode and statement
        time (provenance: source ``start_correction``), the state's subject and class, and a full slot of the state
        or else the corrector."""
        slot = next(
            (k for k in ((state.subject_key, state.attribute_key), (corrector.subject_key, corrector.attribute_key))
             if all(k)),
            (None, None),
        )  # fmt: skip
        live = await vector_slot(session, self.agent_id, write=True)
        vector = await live.refresh(vector, self.embeddings, line)
        return Fact(
            agent_id=self.agent_id,
            content=line,
            subject=state.subject,
            category=state.category,
            source=_START_SUCCESSOR_SOURCE,
            source_episode_id=corrector.source_episode_id,
            mentioned_at=corrector.mentioned_at,
            valid_from=corrector.valid_from,
            valid_to=None,
            event_date=None,
            subject_key=slot[0],
            attribute_key=slot[1],
            **live.values(vector),
            active=True,
        )

    async def _apply_start_correction(
        self,
        cls: dict,
        state: Fact,
        corrector: Fact,
        said: str,
        session: AsyncSession,
        vector: list[float] | None = None,
    ) -> str:
        """A judged start correction; returns the verdict log's action. Only a CORRECTION whose dates are the two
        rows' own (``_said_day``: the judge never supplies a day or a year the user did not say) and that
        ``_correction_ok`` validates on the user's sentence acts. The corrected state is the corrector itself (open,
        no event_date, the state's subject and class, then its slot), or, for a one-day corrector naming no place,
        a derived successor (``_successor_text``, embedded as ``vector``; the corrector stays as written, linked
        ``informed_by``). The wrong state and a proven duplicate move point (``_start_group``) are retired into it
        together, in one savepoint: either refused undoes the whole group (a point cannot replace a span). A
        CORRECTION with other dates abstains; one refused otherwise is flagged; any other verdict keeps both."""
        if cls.get("relation") != "CORRECTION":
            return "discarded"
        judged = (as_date(cls.get("corrected_claim")), as_date(cls.get("corrected_to")))
        if not all(map(self._said_day, (said, said), judged, (state.valid_from, corrector.valid_from))):
            return "discarded"  # the judge's dates are not the stored ones: abstain
        cls = {**cls, "corrected_claim": state.valid_from.isoformat(), "corrected_to": corrector.valid_from.isoformat()}
        # The lookup established the claim: the user turn stands in for the corrector, under the state's subject and
        # keys, so _correction_ok checks the days and the clause.
        view = SimpleNamespace(
            content=said,
            subject=state.subject,
            subject_key=state.subject_key,
            attribute_key=state.attribute_key,
            valid_from=corrector.valid_from,
            valid_to=corrector.valid_to,
            event_date=corrector.event_date,
        )
        points = await self._start_group(state, corrector, session)
        line = self._successor_text(state, corrector)
        if points is None or (line is not None and vector is None):
            return "discarded"
        if self._correction_ok(cls, state, view):
            try:
                async with session.begin_nested():
                    if line is not None:
                        winner = await self._start_successor(session, state, corrector, line, vector)
                        session.add(winner)
                        await session.flush()
                    else:
                        winner = corrector
                        corrector.valid_to, corrector.event_date = None, None
                        corrector.subject, corrector.category = state.subject, state.category
                    for old in (state, *points):
                        if not await self.apply_supersession(winner.id, old.id, session, close=False, corrected=True):
                            raise _GroupRefused(old.id)
                    if line is not None:  # as a learned row: its event, and the corrector it rests on
                        learned = {"fact_id": str(winner.id), "category": winner.category, "subject": winner.subject}
                        await self._emit_event(session, "fact_learned", learned)
                        edge = (winner.id, corrector.id, "fact", "fact", "informed_by", 1.0)
                        await self._create_graph_edge(*edge, session)
                    await self.inherit_conflict_slot_keys(winner.id, [state.id], session)
                    ids = {"state_id": state.id, "successor_id": winner.id, "corrector_id": corrector.id}
                    await self._emit_event(session, _START_CORRECTED_EVENT, {k: str(v) for k, v in ids.items()})
                return "superseded"
            except _GroupRefused as refused:
                logger.info("Start correction %s: %s refused, nothing replaced", corrector.id, refused)
                for f in (state, corrector, *points):
                    await session.refresh(f)
        await self._flag_contradiction_pair(state, corrector, session)
        return "edge_written"

    def _time_relation(self, old: HasInterval, new: HasInterval) -> IntervalRelation | None:
        """The pair's event-time relation under flag S, None with S off.

        A judged conflict is still required before a relation decides anything,
        except ``coexist``: intervals that share no day are skipped before the
        classifier, as F075 skips one-day events on different days.
        """
        return interval_relation(old, new) if self._temporal_supersession_on() else None

    def _close_late_arrival(self, late: Fact, stored: HasInterval) -> None:
        """S: a fact that arrives after ``stored`` but started before it is closed the
        day before ``stored`` starts. Both stay active, and the pair now coexists.

        With exact-day dates a one-day event never closes a state or span: a visit on a day
        does not end a residence.
        """
        if self._exact_days_on() and not is_span(stored) and is_span(late):
            logger.info("Temporal supersession: %s not closed by the one-day event %s", late.id, stored.valid_from)
            return
        late.valid_to = close_before(stored.valid_from)
        logger.info(
            "Temporal supersession: late arrival %s closed at %s (stored fact starts %s)",
            late.id,
            late.valid_to,
            stored.valid_from,
        )

    async def _late_arrival_by_id(
        self,
        new_fact_id: UUID,
        stored: Fact,
        session: AsyncSession,
        keep_both_ids: list[UUID] | None,
    ) -> Interval:
        """The legacy path's late arrival: close the new fact, keep the pair out of
        this learn's contradiction scan, and return the new fact's interval now."""
        if keep_both_ids is not None:
            keep_both_ids.append(stored.id)
        new_fact = await self._get_fact_orm(new_fact_id, session)
        if new_fact is None:
            return Interval(None, None)
        self._close_late_arrival(new_fact, stored)
        return Interval(new_fact.valid_from, new_fact.valid_to)

    def key_budget_exhausted(self) -> bool:
        """Non-consuming peek at the hourly key-classifier budget. Rolls the
        hour bucket forward (resetting the counter) exactly like _key_budget_ok,
        but never consumes a slot."""
        cap = getattr(self._settings, "supersession_classifier_max_per_hour", 500) if self._settings else 500
        if not cap or cap <= 0:
            return False
        bucket = int(time.monotonic() // 3600)
        if bucket != self._key_bucket:
            self._key_bucket = bucket
            self._key_calls = 0
        return self._key_calls >= cap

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

    async def _create_graph_edge(
        self,
        source_id: UUID,
        target_id: UUID,
        source_type: str,
        target_type: str,
        relation: str,
        weight: float,
        session: AsyncSession,
    ) -> None:
        """F022: Create a graph edge as side effect of fact operations.

        Uses a nested savepoint so failures don't abort the outer transaction.
        """
        try:
            from nous.brain.edge_provenance import classify  # F065

            async with session.begin_nested():
                stmt = (
                    pg_insert(GraphEdge)
                    .values(
                        source_id=source_id,
                        target_id=target_id,
                        source_type=source_type,
                        target_type=target_type,
                        agent_id=self.agent_id,
                        relation=relation,
                        weight=weight,
                        auto_linked=True,
                        extraction_method=classify(relation),  # F065
                    )
                    .on_conflict_do_nothing(
                        index_elements=["source_id", "target_id", "relation"],
                    )
                )
                await session.execute(stmt)
        except Exception:
            logger.debug("F022 graph edge creation failed for %s->%s", source_id, target_id)

    # ------------------------------------------------------------------
    # F027: LLM client setter
    # ------------------------------------------------------------------

    def set_llm_client(self, client: LLMClient, model: str | None = None) -> None:
        """F027: Configure LLM client for write-time supersession classifier."""
        self._llm = client
        if model:
            self._llm_model = model

    # ------------------------------------------------------------------
    # F027: Access tracking
    # ------------------------------------------------------------------

    async def track_access(self, fact_ids: list[UUID], retry_ms: int = _TRACK_ACCESS_RETRY_MS) -> None:
        """Update recall_count and last_recalled_at for accessed facts, never holding one row lock while it waits for
        another, so it is never part of a deadlock (with a bulk write in storage order, a foreign key's KEY SHARE or
        another counter). One statement counts every row it can lock at once (id order, FOR NO KEY UPDATE, SKIP
        LOCKED) and commits; each row skipped there is then counted in its own transaction, waiting at most
        ``_TRACK_ACCESS_LOCK_MS`` for it and ``retry_ms`` for all of them (``_TRACK_ACCESS_AWAITED_RETRY_MS`` when a
        caller awaits it). Counting is best effort: a row not counted by then is dropped (logged once, not retried).
        No other count is lost, none counted twice. Each call stamps one time, and last_recalled_at never moves back:
        a retry finishing after a newer call keeps the newer time."""
        if not fact_ids:
            return
        wanted, dropped = sorted(set(fact_ids)), 0
        seen_at = datetime.now(UTC)
        last = func.greatest(Fact.last_recalled_at, seen_at)  # GREATEST ignores NULL
        bump = {"recall_count": Fact.recall_count + 1, "last_recalled_at": last}
        try:
            async with self.db.session() as session:
                free = (
                    select(Fact.id)
                    .where(Fact.id.in_(wanted))
                    .order_by(Fact.id)
                    .with_for_update(key_share=True, skip_locked=True)
                )
                first = update(Fact).where(Fact.id.in_(free)).values(bump).returning(Fact.id)
                counted = set(await session.scalars(first))
                await session.commit()
                deadline = time.monotonic() + retry_ms / 1000
                for fact_id in (i for i in wanted if i not in counted):
                    wait_ms = min(_TRACK_ACCESS_LOCK_MS, int((deadline - time.monotonic()) * 1000))
                    if wait_ms <= 0:
                        dropped += 1
                        continue
                    # The service's own limit (NOUS_DB_LOCK_TIMEOUT_SECONDS) is whole seconds, never stricter.
                    await session.execute(text(f"SET LOCAL lock_timeout = {int(wait_ms)}"))
                    try:
                        await session.execute(update(Fact).where(Fact.id == fact_id).values(bump))
                        await session.commit()
                    except Exception as exc:
                        if getattr(getattr(exc, "orig", None), "sqlstate", None) != "55P03":
                            raise
                        await session.rollback()
                        dropped += 1
        except Exception:
            logger.warning("F027: access tracking failed for %d facts", len(fact_ids), exc_info=True)
        if dropped:
            logger.warning("F027: access tracking waited too long for a row: %d increments dropped", dropped)

    async def reembed_missing(self, limit: int = _REEMBED_MAX_PER_CYCLE) -> int:
        """Embed up to ``limit`` active facts whose embedding is NULL (H-5 backfill).

        _learn() stores the fact with a NULL vector when its embed fails, which
        hides it from vector search and dedup. The text is the one _learn()
        embeds: ``content``. Newest first; failures are classified by
        reembed_rows. No transaction is held while embedding. Returns the
        number re-embedded.
        """
        if not self.embeddings or limit <= 0:
            return 0
        async with self.db.session() as session:
            rows = (
                await session.execute(
                    select(Fact.id, Fact.content)
                    .where(
                        Fact.agent_id == self.agent_id,
                        Fact.active == True,  # noqa: E712
                        (await vector_slot(session, self.agent_id)).orm(Fact).is_(None),
                    )
                    .order_by(Fact.learned_at.desc())
                    .limit(limit)
                )
            ).all()
        vectors = await reembed_rows(self.embeddings, [(row.id, row.content) for row in rows], "Fact")
        if vectors:
            async with self.db.session() as session:
                live = await vector_slot(session, self.agent_id, *vectors.values(), write=True)
                for fact_id, vector in vectors.items():
                    # Only fill a NULL: a vector written meanwhile is newer than ours.
                    await session.execute(
                        update(Fact).where(Fact.id == fact_id, live.orm(Fact).is_(None)).values(**live.values(vector))
                    )
                await session.commit()
        return len(vectors)

    def _fire_track_access(self, fact_ids: list[UUID]) -> None:
        """Fire-and-forget access tracking."""
        if fact_ids:
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(self.track_access(fact_ids))
                _TRACK_ACCESS_TASKS.add(task)
                task.add_done_callback(_TRACK_ACCESS_TASKS.discard)
            except RuntimeError:
                pass  # No running event loop

    # ------------------------------------------------------------------
    # F027: LLM supersession classifier
    # ------------------------------------------------------------------

    async def _classify_fact_pair(self, old_content: str, new_content: str) -> dict | None:
        """Classify relationship between two facts using LLM.

        Returns {relation, current_fact, confidence} or None on failure.
        """
        if self._llm is None:
            return None

        from nous.handlers import call_background_llm_structured

        corrections = self._exact_days_on()
        template = _CORRECTION_PROMPT_TEMPLATE if corrections else _SUPERSESSION_CLASSIFIER_PROMPT_TEMPLATE
        prompt = template.format(
            old=old_content[:500],
            new=new_content[:500],
        )

        return await call_background_llm_structured(
            client=self._llm,
            model=self._llm_model,
            system_prompt="You are a memory management classifier. Analyze fact relationships precisely.",
            user_message=prompt,
            tool_name="classify_facts",
            tool_description="Classify the relationship between two facts.",
            output_schema=_CORRECTION_CLASSIFIER_SCHEMA if corrections else _SUPERSESSION_CLASSIFIER_SCHEMA,
            max_tokens=300,
            purpose="contradiction",
        )

    @staticmethod
    def _log_verdict(path: str, verdict: dict, action: str) -> None:
        """One INFO line per classifier verdict: the path that asked and what followed.

        The model-call row has no field for the verdict, so verdicts are counted from
        this line. Labels only, never fact text. ``action`` is one of: edge_written
        (a refines or contradicts edge, both facts stay), superseded (one fact
        deactivated), kept_both (acted on but both stay: late arrival closed,
        supersession refused, band insert), discarded (verdict not acted on), malformed (exact-day dates only: no
        judgment at all, handled as a missing reply; see ``_judged``).
        """
        logger.info(
            "F027 classifier verdict: path=%s relation=%.20s confidence=%.20s current_fact=%.20s action=%s",
            path,
            verdict.get("relation"),
            verdict.get("confidence"),
            verdict.get("current_fact"),
            action,
        )

    @staticmethod
    def _log_keep_both(reason: str, old_subject: str | None, new_subject: str | None) -> None:
        """Exact-day dates: one INFO line per claim kept beside a near-duplicate no judge ruled on, so deferred
        inserts can be counted. Labels only, never fact text. ``same_subject``: both subjects set and equal
        ignoring case, the pairs the F031 sleep query judges again; other pairs are not judged again."""
        same = bool(old_subject) and bool(new_subject) and old_subject.lower() == new_subject.lower()
        logger.info("Deferred keep-both: action=deferred_keep_both reason=%s same_subject=%s", reason, same)

    async def is_distinct_fact(self, existing_content: str, candidate_content: str) -> bool | None:
        """F377 dedup tiebreaker for the Leg-1 (RRF pre-check) path.

        Returns ``True`` if the candidate is a DISTINCT fact (store it, do not
        dedup), ``False`` if it is a DUPLICATE/paraphrase (dedup), or ``None``
        if the LLM is unavailable or the call fails (with exact-day dates, also
        when the verdict is neither label). Callers MUST fail open on
        ``None`` — i.e. preserve the pre-tiebreaker behaviour (dedup) so the
        learn path is never blocked by a tiebreaker outage.
        """
        if self._llm is None:
            return None

        from nous.handlers import call_background_llm_structured

        prompt = _DEDUP_TIEBREAKER_PROMPT_TEMPLATE.format(
            existing=existing_content[:500],
            candidate=candidate_content[:500],
        )
        try:
            result = await call_background_llm_structured(
                client=self._llm,
                model=self._llm_model,
                system_prompt="You are a memory deduplication classifier. "
                "Decide whether two facts are the same or distinct.",
                user_message=prompt,
                tool_name="classify_dedup",
                tool_description="Decide whether two facts are duplicates or distinct.",
                output_schema=_DEDUP_TIEBREAKER_SCHEMA,
                max_tokens=100,
                purpose="fact_dedup",
            )
        except Exception:
            logger.warning("F377 dedup tiebreaker call failed; failing open", exc_info=True)
            return None

        if not result or "verdict" not in result:
            return None
        if self._exact_days_on() and result["verdict"] not in ("DUPLICATE", "DISTINCT"):
            return None  # an out-of-schema verdict is no verdict
        return result["verdict"] == "DISTINCT"

    async def _same_slot_value_variant(self, input: FactInput, dupe: Fact) -> bool:
        """True when the same-slot pair differs in VALUE (route to conflict
        resolution); False when it is the same statement (confirm as dup).
        Fail-open TO STORE (True): dropping an update is silent data loss
        (audit S1). A stored near-dup is only recoverable by the sleep sweep
        when supersession_key_resolution_enabled (R2) is on — the sweep
        early-returns as a no-op when R2 is off. With R2 off (and no
        input.subject to engage the legacy _supersede_by_subject path), the
        pair simply accumulates KEEP-BOTH, unflagged — fail-safe (existence
        preserved, unmerged) rather than recovered."""
        folded_in = " ".join(input.content.lower().split())
        folded_dupe = " ".join((dupe.content or "").lower().split())
        if folded_in == folded_dupe:
            return False  # identical statement -> dedup
        if not self._band_budget_ok():
            return True  # budget spent -> STORE (never swallow)
        verdict = await self.is_distinct_fact(dupe.content, input.content)
        if verdict is None:
            return True  # LLM down -> STORE (never swallow)
        return verdict  # DISTINCT -> route; DUPLICATE -> dedup

    # ------------------------------------------------------------------
    # F027: Retrieval soft suppression
    # ------------------------------------------------------------------

    @staticmethod
    def apply_supersession_filter(results: list[FactSummary]) -> list[FactSummary]:
        """Apply soft suppression to superseded facts in search results.

        - If superseded_by is set and superseder is in result set -> drop old fact
        - If superseded_by is set but superseder absent -> score *= 0.3
        - If confidence < 0.5 -> score *= confidence
        Uses model_copy for immutability. Re-sorts by adjusted score.
        """
        if not results:
            return results

        result_ids = {r.id for r in results}
        filtered: list[FactSummary] = []

        for r in results:
            if r.superseded_by is not None:
                if r.superseded_by in result_ids:
                    # Superseder present in results — drop old fact entirely
                    continue
                # Superseder absent — soft penalty
                adjusted_score = (r.score or 0.0) * 0.3
                r = r.model_copy(update={"score": adjusted_score})

            if r.confidence < 0.5:
                adjusted_score = (r.score or 0.0) * r.confidence
                r = r.model_copy(update={"score": adjusted_score})

            filtered.append(r)

        # Re-sort by adjusted score descending
        filtered.sort(key=lambda x: x.score or 0.0, reverse=True)
        return filtered

    # ------------------------------------------------------------------
    # learn()
    # ------------------------------------------------------------------

    def _min_content_chars(self, source: str | None) -> int:
        settings = self._settings
        if source in ("inline_correction", "correction_extraction"):
            return settings.correction_min_principle_chars if settings else 20
        if settings is None:
            return 15
        if source == "enumerative_extractor":
            return settings.enumerative_min_content_chars
        if source == "exemplar_extractor":
            return settings.exemplar_min_content_chars
        return settings.fact_min_content_chars

    async def learn(
        self,
        input: FactInput,
        exclude_ids: list[UUID] | None = None,
        check_contradictions: bool = True,
        session: AsyncSession | None = None,
        encoded_frame: str | None = None,
        encoded_censors: list[str] | None = None,
        precomputed_embedding: list[float] | None = None,
        unjudged_ids: list[UUID] | None = None,
    ) -> FactDetail | FactRejected:
        """Store a new fact with deduplication.

        Args:
            input: Fact data to store.
            exclude_ids: Fact IDs to exclude from dedup check (P1-2).
                Used by supersede/contradict to avoid matching the old fact.
            check_contradictions: Whether to check for contradictions and
                domain thresholds. Set False for bulk imports. Default True.
            session: Optional session for transaction injection.
            encoded_frame: Frame active when this fact was learned (003.2).
            encoded_censors: Censors active when this fact was learned (003.2).
            precomputed_embedding: Pre-computed vector to use verbatim instead
                of calling the embedder.  Enables RC-2 batched ingest (Task 4).
            unjudged_ids: Exact-day dates: facts the fact extractor's Leg 1
                dedup tiebreaker gave no verdict on, with other words. A native
                dedup hit among them that would be confirmed unjudged (>= 0.95)
                is kept beside the new fact instead, "deferred" as a band hit.
        """
        # W-1: precompute the admission LLM utility BEFORE opening the write
        # session, so the Haiku call doesn't hold a pooled connection through
        # the dedup/insert transaction (+ the W-8 advisory lock). Gated on the
        # same content floor _learn applies, and skipped for bypass sources
        # inside precompute_utility — so the only wasted call is for a fact that
        # later turns out to be a Leg-2 dupe (rare; Leg-1 filters most upstream).
        #
        # Only precompute when learn() owns the session (`session is None`).
        # With an injected session the caller's transaction is already open
        # (e.g. CognitiveLayer.end_session updates the episode on its session
        # before calling heart.learn(..., session=session)), so running the
        # Haiku call here would still pin the caller's connection — no better
        # than the inline score() call. For injected sessions we pass
        # utility_override=None and score() computes utility inline, exactly as
        # before W-1. Moving the call ahead of an injected caller's transaction
        # is that caller's responsibility.
        utility_override: float | None = None
        min_chars = self._min_content_chars(input.source)
        if (
            session is None
            and self._admission_controller is not None
            and (min_chars == 0 or len(input.content.strip()) >= min_chars)
        ):
            utility_override = await self._admission_controller.precompute_utility(input)

        if session is None:
            mode = getattr(self._settings, "fact_replacement_mode", "off")
            batch = None
            if mode in ("shadow", "on") and self._llm is not None and input.source not in _REPLACEMENT_EXCLUDES:
                batch = replacement.Batch(mode)
            async with self.db.session() as session:
                try:
                    result = await self._learn(
                        input,
                        list(exclude_ids or []),
                        check_contradictions,
                        session,
                        encoded_frame=encoded_frame,
                        encoded_censors=encoded_censors,
                        utility_override=utility_override,
                        precomputed_embedding=precomputed_embedding,
                        unjudged_ids=unjudged_ids,
                        replacement_batch=batch,
                    )
                    await session.commit()
                finally:
                    # codex P2 round 2: _learn's in-txn cache=None (at either
                    # entity-write site) can be undone by a concurrent
                    # recall that rebuilds + re-caches entity_key_vocabulary()
                    # before THIS transaction commits — under READ COMMITTED
                    # isolation that rebuild can't see the uncommitted row,
                    # so it re-caches a stale vocab with no further trigger
                    # to invalidate it for the rest of the TTL. Re-invalidate
                    # here, after commit succeeds (the common case) or on
                    # exception (a poisoned cache is still worth clearing —
                    # it's only a cache, so over-invalidating on failure or
                    # on a rejected fact is harmless).
                    # codex P2 round 3: also bump the generation counter here
                    # — a rebuild that captured `gen` in the narrow window
                    # AFTER the write site's own bump but BEFORE this commit
                    # (so it still read the pre-commit, stale data) needs
                    # this SECOND bump to be detected as stale; the write
                    # site's bump alone only protects readers that captured
                    # `gen` before the write started.
                    # codex P2 round 5: gate this on the CALL-LOCAL
                    # `input.entity_keys` rather than a shared instance flag.
                    # A shared `self._entity_vocab_dirty` broke under two
                    # overlapping learn() calls with entity_keys: whichever
                    # call's `finally` ran first would clear the flag the
                    # OTHER call had set, so the second call's own commit
                    # never triggered its own post-commit invalidation —
                    # `input` is this call's own local variable, so there is
                    # no cross-talk between concurrent calls.
                    # codex P2 round 13: reuse invalidate_entity_vocab() (DRY)
                    # — the same post-commit invalidation is now also needed
                    # at inherit_conflict_slot_keys's caller-owned commit
                    # points (supersede, sleep_handler merge sites).
                    # codex P2 round 16: widened to also cover a subject-only
                    # write (no entity_keys) — _learn's insert block now
                    # seeds an entity row from input.subject_key alone, so
                    # this gate must match its own `input.subject_key or
                    # input.entity_keys` condition.
                    if input.entity_keys or input.subject_key:
                        self.invalidate_entity_vocab()
                    # F086: sibling invalidation for has_exemplars(). The
                    # entity-vocab gate above never fires for exemplar facts
                    # (subject_key is deliberately None, entity_keys is
                    # deliberately empty — see exemplar_ingest.py), so this
                    # needs its own gate on input.source.
                    if input.source == "exemplar_extractor":
                        self._invalidate_exemplar_cache()
                    if input.source == OUTSIDE_REPORT_SOURCE:
                        self._no_outside_reports_at = None
            if batch and batch.older and isinstance(result, FactDetail) and result.active and not result.superseded_by:
                self._schedule_replacements(batch)
            return result
        # Injected-session callers own their own commit point, so there is no
        # place here to re-invalidate post-commit — the 300s TTL remains the
        # sole staleness bound for this path. No current caller passes
        # entity_keys through an injected session.
        return await self._learn(
            input,
            list(exclude_ids or []),
            check_contradictions,
            session,
            encoded_frame=encoded_frame,
            encoded_censors=encoded_censors,
            utility_override=utility_override,
            precomputed_embedding=precomputed_embedding,
            unjudged_ids=unjudged_ids,
        )

    async def _embed_with_retry(self, embed_text: str, *, attempts: int = 2) -> list[float] | None:
        """Embed with one retry; on final failure log ERROR (not a quiet warning).

        Mirrors ``ProcedureManager._embed_with_retry``. A transient embedding
        outage would otherwise insert a burst of facts with NULL embeddings —
        invisible to vector search AND the dedup cosine gate, i.e. permanently
        undedupable duplicates. The retry absorbs the common transient blip; on
        persistent failure we still persist the fact (never hard-delete memory)
        but with a LOUD error so a NULL row is recoverable, not silent.

        Returns ``None`` when no provider is configured (intentional — the row is
        stored without dedup) OR after all attempts fail (distinguished only by
        the log level: no-provider is silent, failure is ERROR).
        """
        if not self.embeddings:
            return None
        for attempt in range(1, attempts + 1):
            try:
                return await self.embeddings.embed(embed_text)
            except Exception:
                if attempt >= attempts:
                    logger.error(
                        "Embedding generation failed after %d attempts; storing fact with "
                        "NULL embedding (invisible to vector search/dedup until re-embedded)",
                        attempts,
                    )
                    return None
                logger.warning("Embedding attempt %d/%d failed for fact learn, retrying", attempt, attempts)
        return None

    async def _learn(
        self,
        input: FactInput,
        exclude_ids: list[UUID],
        check_contradictions: bool,
        session: AsyncSession,
        *,
        encoded_frame: str | None = None,
        encoded_censors: list[str] | None = None,
        utility_override: float | None = None,
        precomputed_embedding: list[float] | None = None,
        unjudged_ids: list[UUID] | None = None,
        replacement_batch: replacement.Batch | None = None,
    ) -> FactDetail | FactRejected:
        # F086: exemplar facts (utterance/label ICL pairs) are stored verbatim
        # with an intentionally identical subject and subject_key=None. They must
        # bypass every conflict/supersession/actionability path below — different
        # labels are distinct exemplars (the dedup label-guard enforces that), and
        # the legacy subject-supersession, band classifier, contradiction scan, and
        # F047 classifier would otherwise destroy pairs or fire per-fact LLM calls.
        is_exemplar = input.source == "exemplar_extractor"
        mail_key = None
        if input.source == OUTSIDE_REPORT_SOURCE:
            if "email" in input.tags:
                mail_key = next((tag for tag in input.tags if tag.startswith("mail-source:")), None)
            # Stored beside what is known, never instead of it: it supersedes and contradicts nothing.
            check_contradictions = False
        min_chars = self._min_content_chars(input.source)
        if min_chars and len(input.content.strip()) < min_chars:
            logger.info(
                "Fact rejected by min-content floor (%d < %d): %.60s",
                len(input.content.strip()),
                min_chars,
                input.content,
            )
            return FactRejected(
                content=input.content,
                composite_score=0.0,
                threshold=0.0,
                scores={},
                explanation=f"Content too short (< {min_chars} chars)",
            )

        # W-8: serialize concurrent learns of identical content for this agent so
        # two racing callers (e.g. the fact_extractor tiebreaker runs its
        # LLM check outside any transaction) can't both pass dedup and
        # double-insert. The transaction-scoped advisory lock releases on
        # commit/rollback and is keyed per (agent, content), so distinct content
        # never serializes. The existing event_date-aware dedup below then runs
        # under the lock and decides correctly (F075 distinct-date facts still
        # coexist — the lock only orders the racers, it doesn't dedup).
        # Postgres-only (pg_advisory_xact_lock); the SQLite test backend is
        # serial, so there is no cross-connection race to protect there.
        await self._lock_agent(session)  # exact-day dates: before every other lock of this write
        if session.bind is not None and session.bind.dialect.name == "postgresql":
            # The racer waits for the first learner however long that takes, as
            # it always has: the lock timeout is lifted for this one statement.
            # DEFAULT is the value the connection was opened with.
            lifted = bool(self.db.lock_timeout_seconds)
            if lifted:
                await session.execute(text("SET LOCAL lock_timeout = 0"))
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": f"fact_learn:{self.agent_id}:{mail_key or input.content}"},
            )
            if lifted:
                await session.execute(text("SET LOCAL lock_timeout = DEFAULT"))

        # Generate embedding (retry once; persistent failure logs ERROR and
        # stores a NULL-embed row rather than dropping the fact — 1b).
        # RC-2: when caller provides a precomputed vector, skip the embedder
        # entirely so batched ingest (Task 4) can embed once per batch.
        embedding = (
            precomputed_embedding if precomputed_embedding is not None else await self._embed_with_retry(input.content)
        )

        live = await vector_slot(session, self.agent_id, write=True)
        embedding = await live.refresh(embedding, self.embeddings, input.content)
        if live.watching:
            check_contradictions = False

        # Near-duplicate detection: cosine similarity > threshold.
        # F075: pass candidate's event_date so _find_duplicate prefers same-date
        # matches over different-date ones above threshold.
        #
        # Audit S3 (2026-06-09): when the operator lowers the dedup threshold
        # below the contradiction band (prod runs 0.80 vs band 0.85-0.95),
        # a blind _confirm would swallow the band entirely — a CONFLICTING
        # fact at 0.86 would increment confirmation_count on the stale fact
        # and be discarded. So in-band dupes are classified (same F027
        # classifier _find_contradiction uses) BEFORE confirming, and routed:
        # UNRELATED/REFINEMENT/UPDATE-new/CONTRADICTION proceed to insert
        # with a post-flush action; only UPDATE-old, low-confidence verdicts,
        # classifier failure, or out-of-band similarity confirm the dupe.
        band_action: str | None = None
        band_dupe: Fact | None = None
        band_sim: float = 0.0
        band_before: str | None = None
        routed_dupe_id: UUID | None = None  # Gate-1 D2: same-slot value-variant routed past dedup
        band_judged = False  # the band classified the dupe itself (an unjudged Leg 1 hit is logged below otherwise)
        # Codex r10: every above-threshold row _find_duplicate examines,
        # regardless of which one it ultimately selects — used below to
        # widen the admission novelty exclusion when D2 routing fires (a
        # row r7's slot narrowing skipped is exactly as close to the
        # candidate as the routed dupe, so it is equally non-novel context).
        probed_ids: list[UUID] = []
        # Above-threshold rows whose interval shares no day with the input's, a span on one side at least:
        # distinct facts, kept out of novelty.
        coexist_ids: list[UUID] = []
        # Exact-day dates: above-threshold rows naming a different event period; kept out of conflict resolution too.
        period_ids: list[UUID] = []
        if is_exemplar:
            # Codex r16 (F086): exemplar dedup is an EXACT-content probe, never
            # cosine. A byte-identical repeat (chunk-overlap copy / resample
            # re-ingest) confirms; anything else stores, so similar-but-distinct
            # same-label utterances are always preserved for the kNN read leg —
            # regardless of fact_native_cosine_threshold. Fall through to INSERT
            # when no exact match, skipping cosine dedup + all band/D2 logic.
            exact_dupe = await self._find_exemplar_exact_dupe(input.content, session)
            if exact_dupe is not None:
                return await self._confirm_duplicate(exact_dupe, input, session)
        elif mail_key:
            # Under the source lock, a reread finds its original report. Similar invoices with different
            # UIDs must never collapse into one memory, even when their text is identical.
            # The first entry also matches a single report saved before entries were numbered. A chat answer (#0)
            # adds nothing to a mail already remembered, but never stands in for the first topic of a later review.
            base, _, number = mail_key.rpartition("#")
            keys = {"0": [mail_key, f"{base}#1", base], "1": [mail_key, base]}.get(number, [mail_key])
            existing = await session.scalar(select(Fact).where(
                Fact.agent_id == self.agent_id, Fact.active.is_(True),
                Fact.source == OUTSIDE_REPORT_SOURCE, Fact.tags.overlap(keys),
            ).limit(1))
            if existing is not None:
                return self._to_detail(existing)
        elif embedding is not None and not live.watching:
            # Codex r7: tell the selector which slot the D2 guard cares about
            # so a cross-slot near-duplicate (closer in embedding space, but
            # from an unrelated conflict slot) cannot mask a same-slot
            # value-variant sitting just below it — the guard can only route
            # what _find_duplicate surfaces. Only set when the guard could
            # actually fire below (mirrors its own gating minus the dupe-side
            # key check, which isn't known until a candidate is selected);
            # every other learn() call passes prefer_slot=None and is
            # unaffected.
            prefer_slot = (
                (input.subject_key, input.attribute_key)
                if (
                    check_contradictions
                    and getattr(self._settings, "same_slot_conflict_routing_enabled", True)
                    and input.subject_key
                    and input.attribute_key
                )
                else None
            )
            # Codex r16: normal inputs only — exemplar rows are excluded at the
            # SQL level inside _find_duplicate (exemplar inputs never reach here).
            found = await self._find_duplicate(
                embedding,
                exclude_ids,
                session,
                candidate_event_date=input.event_date,
                prefer_slot=prefer_slot,
                probed_ids=probed_ids,
                tier1_only=input.category in _TIER1_CATEGORIES,
                outside=input.source == OUTSIDE_REPORT_SOURCE,
                candidate_interval=input,
                coexist_ids=coexist_ids,
                candidate_text=input.content,
                period_ids=period_ids,
            )
            if found is not None:
                dupe, dupe_similarity = found
                # F075 dedup bypass: distinct event_dates = distinct events.
                # Same entity, same content shape, but on different dates is
                # not a duplicate — it's a separate event temporal_reasoning
                # needs preserved (e.g., API key obtained March 10 vs rotated
                # March 12). Fall through to session.add(fact) below.
                if input.event_date is not None and dupe.event_date is not None and input.event_date != dupe.event_date:
                    pass  # do NOT return; treat as new event
                elif (
                    # Codex r6: routing exists to FEED a resolver
                    # (_resolve_key_conflicts / legacy _supersede_by_subject /
                    # _find_contradiction) — every one of those is itself gated
                    # on check_contradictions. When the caller disables conflict
                    # work (e.g. a bulk-import/sentinel path), routing would
                    # insert an unadjudicated near-dupe that NO resolver will
                    # ever see, accumulating silently. First term so False
                    # short-circuits before the settings getattr or the
                    # is_distinct_fact budget/LLM call below.
                    check_contradictions
                    and getattr(self._settings, "same_slot_conflict_routing_enabled", True)
                    and input.subject_key
                    and input.attribute_key
                    and dupe.subject_key
                    and dupe.attribute_key
                    and input.subject_key == dupe.subject_key
                    and input.attribute_key == dupe.attribute_key
                    and await self._same_slot_value_variant(input, dupe)
                ):
                    # Gate-1 D2: a same-conflict-slot pair with a DIFFERENT value is
                    # an update/contradiction, not a duplicate — it must reach the
                    # F027/F084 resolver. The blind-confirm at similarity >= 0.95
                    # (CONTRADICTION_SIMILARITY_MAX) was silently swallowing exactly
                    # these (39pp of MAB answer statements). Fall through to INSERT;
                    # with R2 (supersession_key_resolution_enabled) on, adjudication
                    # happens in _resolve_key_conflicts below. With R2 OFF, the sleep
                    # sweep (_phase_sweep_key_conflicts) does NOT recover this pair —
                    # it early-returns when the flag is off — so resolution falls to
                    # the legacy _supersede_by_subject path, and only when the caller
                    # also set input.subject (later wins); if neither applies, the
                    # pair simply accumulates KEEP-BOTH, unflagged. Fail-safe: this
                    # still beats the pre-fix silent swallow — both facts exist and
                    # are retrievable, they are just unmerged. The dupe is shielded
                    # ONLY from _find_contradiction re-processing (safe_excludes
                    # below) — it MUST remain visible to _resolve_key_conflicts.
                    routed_dupe_id = dupe.id
                else:
                    # Exact-day dates: the dupe as judged, rechecked before a verdict touches it (``_unchanged``)
                    band_before = self._deferred_key(dupe, dupe) if self._exact_days_on() else None
                    band_action = await self._classify_dupe_in_band(dupe, dupe_similarity, input, check_contradictions)
                    band_judged = band_action is not None
                    if band_action is None and dupe.id in (unjudged_ids or ()):
                        # Leg 1's tiebreaker gave no verdict on these other words: only positive duplicate evidence
                        # folds them, never a weak or directionless band verdict, or none (>= 0.95).
                        if dupe_similarity < self.CONTRADICTION_SIMILARITY_MAX:
                            band_action = self._unjudged(dupe, input, "band_weak_verdict")
                            band_judged = band_action is not None  # logged its keep-both line
                        elif self._exact_days_on():
                            band_action = "deferred"  # logged below, as Leg 1's
                    if band_action is None or band_action == "duplicate":
                        # Confirm existing fact instead of creating new. Its
                        # metadata moves onto the existing fact only for a true
                        # duplicate: >= 0.95, or judged DUPLICATE in the band.
                        if band_before is None or await self._still_dupe(dupe, input, session, coexist_ids, period_ids):
                            return await self._confirm_duplicate(
                                dupe,
                                input,
                                session,
                                copy_metadata=(
                                    dupe_similarity >= self.CONTRADICTION_SIMILARITY_MAX or band_action == "duplicate"
                                ),
                            )
                        band_action = None  # exact-day dates: the dupe changed since the read, the input is its own
                    else:
                        # Routed: insert proceeds; exclude the dupe from the
                        # supersession + contradiction passes below so it is
                        # not re-classified or superseded against the verdict.
                        band_dupe = dupe
                        band_sim = dupe_similarity
                        exclude_ids.append(dupe.id)

        # F023: Admission gate — score candidate before storage
        admission_result: AdmissionResult | None = None
        # The review of a listed sender's mail keeps every topic: the score would refuse the later ones as too
        # like the first, and one refusal drops the whole mail. A chat answer (#0) is scored as any report.
        reviewed_mail = mail_key is not None and not mail_key.endswith("#0")
        if self._admission_controller is not None and not reviewed_mail:
            # Codex r2: the routed dupe (Gate-1 D2) must NOT feed this
            # candidate's novelty term — it is definitionally near-identical
            # (that's why it hit the >= fact_native_cosine_threshold dedup
            # check), so leaving it visible to _find_max_similarity would
            # collapse novelty to ~0 and let admission REJECT the very pair
            # R2 must adjudicate, reintroducing a drop path. Admission-only
            # exclusion list — exclude_ids itself (which feeds
            # _resolve_key_conflicts below) is untouched; R2 visibility is
            # unchanged (Amendment 1).
            #
            # Codex r4: the routed dupe alone is insufficient when the
            # conflict slot holds MORE than one active variant — a second,
            # non-routed same-slot fact (one _find_duplicate's cosine
            # threshold didn't flag, because its embedding differs, but
            # _find_max_similarity's nearest-active-fact scan still finds)
            # can equally collapse novelty and get this candidate
            # admission-rejected before R2 ever sees the cluster. When
            # routing fired, exclude every active same-slot fact. Served by
            # idx_facts_conflict_slot.
            #
            # Codex r5: UNCAPPED — do not bound this query by
            # supersession_key_candidates_cap. That cap bounds R2's
            # ADJUDICATION reach (which pairs get resolved after storage);
            # this exclusion protects STORAGE itself (admission runs
            # BEFORE the fact exists). A cluster member outside R2's cap can
            # still be the nearest active neighbor and zero novelty, so
            # correctness here must not depend on the cap — real conflict
            # clusters are small in practice.
            #
            # Codex r10: also union in probed_ids — every above-threshold
            # row _find_duplicate examined, including ones r7's slot
            # narrowing SKIPPED (e.g. a closer cross-slot row from a
            # different conflict slot than the routed pair, which the
            # same-slot query above can't see). Everything the dedup probe
            # saw above threshold is definitionally non-novel context for a
            # routed correction — none of it may zero the novelty term.
            if routed_dupe_id is not None:
                same_slot_rows = await session.execute(
                    select(Fact.id).where(
                        Fact.agent_id == self.agent_id,
                        Fact.active == True,  # noqa: E712
                        Fact.subject_key == input.subject_key,
                        Fact.attribute_key == input.attribute_key,
                    )
                )
                same_slot_ids = [row[0] for row in same_slot_rows.all()]
                admission_excludes = list({*exclude_ids, routed_dupe_id, *same_slot_ids, *probed_ids})
            else:
                admission_excludes = list({*exclude_ids, *coexist_ids})
            if unjudged_ids:  # exact-day dates: a claim left unjudged beside them is no less novel for them
                admission_excludes = list({*admission_excludes, *unjudged_ids})
            max_sim = (
                await self._find_max_similarity(
                    embedding,
                    admission_excludes,
                    session,
                    tier1_only=input.category in _TIER1_CATEGORIES,
                    outside=input.source == OUTSIDE_REPORT_SOURCE,
                )
                if embedding
                else None
            )
            source_text = await self._get_source_text(input, session)

            admission_result = await self._admission_controller.score(
                input,
                embedding,
                max_sim,
                source_text,
                session,
                utility_override=utility_override,
                **({"observe": live.watching, "threshold": live.cutoff("admission_threshold", None)}
                   if live.generation else {}),
            )
            if not admission_result.admitted and not live.watching:
                logger.info(
                    "Fact rejected by admission: %s — %s",
                    input.content[:80],
                    admission_result.explanation,
                )
                await self._emit_event(
                    session,
                    "fact_rejected",
                    {
                        "content": input.content[:200],
                        "source": input.source,
                        "scores": admission_result.scores,
                        "composite_score": admission_result.composite_score,
                    },
                )
                return FactRejected(
                    content=input.content,
                    composite_score=admission_result.composite_score,
                    threshold=admission_result.threshold,
                    scores=admission_result.scores,
                    explanation=admission_result.explanation,
                )

        # F047: Classify actionability at learn time.
        # Failure is non-fatal — fact still saved with actionable=NULL and
        # the heartbeat falls back to the legacy heuristic path for it.
        actionable_verdict: bool | None = None
        actionable_conf: float | None = None
        if input.source == OUTSIDE_REPORT_SOURCE:
            actionable_verdict = False  # what a page asks for is not a pending action
        elif is_exemplar:
            # F086 zero-LLM: exemplar facts are ICL utterance/label pairs, never
            # heartbeat-actionable. Hard-set False without the tier-3 Haiku call
            # (which would otherwise fire per fact, up to exemplar_max_per_episode).
            actionable_verdict = False
        elif self._actionability_classifier is not None:
            try:
                actionable_verdict, actionable_conf, _tier = await self._actionability_classifier.classify(
                    input.content,
                    input.category,
                    list(input.tags or []),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("F047: actionability classify failed for new fact", exc_info=True)

        fact = Fact(
            agent_id=self.agent_id,
            content=input.content,
            category=input.category,
            subject=input.subject,
            confidence=input.confidence,
            source=input.source,
            source_episode_id=input.source_episode_id,
            source_decision_id=input.source_decision_id,
            contradiction_of=input.contradiction_of,
            tags=input.tags or None,
            **live.values(embedding),
            encoded_frame=encoded_frame,
            encoded_censors=encoded_censors,
            admission_score=admission_result.composite_score if admission_result else None,
            admission_scores=(
                admission_result.scores
                if admission_result and not admission_result.bypassed and admission_result.scores
                else None
            ),
            actionable=actionable_verdict,
            actionable_confidence=actionable_conf,
            # F075: pure-sink semantics. _learn never injects values into
            # these fields — producers (Layer 1a/1b/Layer 4 backfill) decide.
            # Non-F075 callers (tools.py learn_fact, REST endpoint,
            # knowledge_extractor) leave both at None → backfill-eligible.
            event_date=input.event_date,
            event_date_classified_at=input.event_date_classified_at,
            # 097: pure sinks too. FactInput's validator already made a dated
            # input a one-day interval; mentioned_at is what the producer set
            # (None from the REST/MCP paths).
            valid_from=input.valid_from,
            valid_to=input.valid_to,
            mentioned_at=input.mentioned_at,
            subject_key=input.subject_key,
            attribute_key=input.attribute_key,
            source_ordinal=input.source_ordinal,
            overrides_prior=input.overrides_prior if input.overrides_prior else None,
        )
        if self._exact_days_on():  # a correction checking this day for a twin waits for this insert, or it for it
            await self._lock_days(session, fact)
        session.add(fact)
        await session.flush()

        # R3.1 (F085): index entity-key rows in the same transaction as the fact.
        # codex P2 round 16: the candidate list unions the subject key FIRST
        # with entity_keys — mirrors the extractor's own subject-first union
        # and the backfill's phase_seed. Without this, a direct
        # FactInput(subject_key=..., attribute_key=...) with no entity_keys
        # wrote ZERO entity rows: visible to R2 same-key supersession (which
        # reads facts.subject_key directly) but invisible to the keyed
        # retrieval leg until an operator ran phase_seed. The block now
        # fires when EITHER subject_key or entity_keys is present.
        if input.subject_key or input.entity_keys:
            seen_keys: set[str] = set()
            max_keys = self._settings.entity_keys_max_per_fact if self._settings else 8
            min_chars = self._settings.entity_key_min_chars if self._settings else 3
            for raw_key in (input.subject_key, *input.entity_keys):
                if raw_key is None:
                    continue
                nk = normalize_key(raw_key)  # defensive re-normalize; idempotent (R3.2)
                # codex P2 round 4: enforce the same stop-policy the
                # extractor applies (enumerative_extractor.py:327) — a
                # caller passing FactInput.entity_keys directly to
                # Heart.learn bypasses the extractor entirely, so without
                # this gate junk keys ("red", "1876", "ab") would persist.
                # A scalar-only subject_key ("red") is filtered here too —
                # zero rows, no crash (round 16).
                if nk and nk not in seen_keys and is_keyable_entity(nk, min_chars=min_chars):
                    seen_keys.add(nk)
                    session.add(FactEntityKey(fact_id=fact.id, entity_key=nk, agent_id=self.agent_id))
                if len(seen_keys) >= max_keys:
                    break
            # codex P2: new entity keys just entered the vocab — invalidate
            # so the next recall's keyed leg sees them without waiting out
            # the TTL. codex P2 round 2: this transaction is still open (not
            # committed until learn() returns) — learn()'s finally performs
            # the actual post-commit re-invalidation (round 5: gated on this
            # call's own `input.entity_keys`, not a shared flag; round 16:
            # widened to `input.entity_keys or input.subject_key`). codex P2
            # round 3: bump the generation counter too, so a rebuild already
            # in flight when we reach this line (captured `gen` before this
            # point) is detected as stale by entity_key_vocabulary()'s
            # post-query check, even if it finishes reading pre-commit data.
            self._entity_vocab_cache = None
            self._entity_vocab_gen += 1

        # codex P2 round 9: stamping is a TRUE TRI-STATE signal, independent
        # of whether entity_keys was non-empty or any candidate survived the
        # stop-policy above. entity_extraction_complete alone answers "did an
        # entity-aware producer finish extracting this fact's participating
        # entities" — it is an explicit producer opt-in (default False as of
        # round 9), so legacy/non-entity-aware producers (fact_extractor,
        # learn_fact tool, REST endpoint) never set it and correctly stay
        # unstamped/backfill-eligible. Zero ACCEPTED keys (e.g. a
        # scalar-only subject with no object-side entities) is still a
        # VALID completion for an entity-aware producer — gating the stamp
        # on `input.entity_keys` non-empty (the round 6 behavior) would
        # leave those facts permanently re-sent to the LLM by every
        # backfill run, since they can never legitimately produce a
        # non-empty entity_keys list. codex P2 round 16: this stays
        # completely independent of the subject-key seeding above too — a
        # subject-only write (no entity_keys, entity_extraction_complete
        # not set) leaves this NULL, so value-side extraction still
        # revisits the fact later via the backfill's IS NULL predicate.
        if input.entity_extraction_complete:
            fact.entity_keys_extracted_at = datetime.now(UTC)

        # Audit S3: apply the in-band dupe verdict now that the new fact
        # has an id. Returns a ContradictionWarning for CONTRADICTION.
        band_warning: ContradictionWarning | None = None
        if band_action is not None and band_dupe is not None:
            # Exact-day dates (Codex round-6 answers, item 2): a verdict that retires or flags the dupe is discarded
            # when another write changed it during the judgment; the new fact stays.
            if (
                band_before is None
                or band_action not in ("supersede_old", "contradiction")
                or await self._unchanged(band_dupe, band_dupe, band_before, session)
            ):
                band_warning = await self._apply_band_action(fact, band_dupe, band_action, band_sim, session)
        for kept_id in unjudged_ids or ():  # Leg 1's tiebreaker gave no verdict: kept beside it (exact-day dates)
            if band_judged and band_dupe is not None and band_dupe.id == kept_id:
                continue  # the band ruled on it, or logged its own keep-both
            kept = band_dupe if band_dupe is not None and band_dupe.id == kept_id else None
            kept = kept or await self._get_fact_orm(kept_id, session)
            self._log_keep_both("leg1_tiebreaker_no_verdict", kept.subject if kept else None, input.subject)

        # Subject + similarity supersession (006.2)
        # F075: pass the new fact's event_date so supersession can bypass
        # candidates with distinct dates — same entity on a different date
        # is a new event, not a supersession.
        # Audit S11: exclude_ids threaded through so facts the F377
        # tiebreaker (or the band classifier above) just ruled distinct
        # are not silently superseded against that verdict.
        # 064 R2: skip legacy path ONLY when keyed resolution will actually
        # handle this fact (R2 enabled AND both keys present). With R2 off
        # or a key missing the legacy subject path is the only write-time
        # supersession guard — skipping it leaves stale unkeyed same-subject
        # rows active (codex r5).
        # Codex r11 FIX 1: pairs flagged KEEP-BOTH by either resolver below
        # (legacy subject path or R2 keyed path) are collected here so the
        # post-insert _find_contradiction scan (safe_excludes, below) does
        # not re-discover and re-decrement the same already-flagged pair.
        keep_both_ids: list[UUID] = []
        # The wider check must not overrule another resolver, even when its judgment kept both
        # without a warning (for example a refinement). Leave the original high band unchanged.
        resolved = replacement_batch.resolved if replacement_batch is not None else None
        new_fact_lost = False  # codex r11: set True when either resolver deactivates the new fact
        # Exact-day dates: a row naming a different event period is a separate fact, never a conflict.
        resolve_excludes = [*exclude_ids, *period_ids]
        claimed = None
        if check_contradictions and not is_exemplar and embedding is not None and self._exact_days_on():
            # Exact-day dates: a start correction's evidence gate owns its pair before the subject, key and scan
            # paths, so none of them judges it on the stored texts (a judged move would close the corrector the day
            # before the wrong start). A failure undoes only its own writes: the fact is kept.
            try:
                async with session.begin_nested():
                    claimed = await self._correct_start(fact, session)
            except Exception:
                logger.warning("Start correction for %s failed: nothing corrected", fact.id, exc_info=True)
                try:
                    await session.refresh(fact)
                except Exception:  # the savepoint already expired it; a failed refresh must not cost the fact
                    logger.warning("Refresh of %s after a failed start correction failed", fact.id, exc_info=True)
            if claimed:
                resolve_excludes += claimed
                keep_both_ids += claimed
                new_fact_lost = fact.active is False  # a wrong state written after its correction, now retired
        if band_action == "deferred" and band_dupe is not None and band_dupe.id not in (claimed or []):
            # A pair the gate owns gets its own record only. shortcut: dedup's move rules keep a start correction's
            # rows out of the band today (their dates never confirm), so this guards a future change of those rules.
            await self._defer_correction(band_dupe, fact, session)
        if (
            check_contradictions
            and not is_exemplar
            and not new_fact_lost
            and input.subject
            and embedding is not None
            and not (
                getattr(self._settings, "supersession_key_resolution_enabled", False) is True
                and input.subject_key
                and input.attribute_key
            )
        ):
            # Codex r11 FIX 2: the legacy path can also deactivate the new
            # fact via statement-order resolution (existing fact wins) —
            # mirror _resolve_key_conflicts' bool contract so _learn gates
            # the post-insert scan + domain threshold on this path too.
            new_fact_lost = await self._supersede_by_subject(
                fact.id,
                input.subject,
                embedding,
                session,
                new_content=input.content,
                new_event_date=input.event_date,
                exclude_ids=resolve_excludes,
                keep_both_ids=keep_both_ids,
                resolved=resolved,
                new_category=input.category,
                new_interval=Interval(input.valid_from, input.valid_to),
            )

        if (
            check_contradictions
            and not new_fact_lost
            and getattr(self._settings, "supersession_key_resolution_enabled", False) is True
            and input.subject_key
            and input.attribute_key
        ):
            new_fact_lost = await self._resolve_key_conflicts(
                fact,
                input,
                session,
                resolve_excludes,
                keep_both_ids=keep_both_ids,
                resolved=resolved,
            )

        await self._emit_event(
            session,
            "fact_learned",
            {
                "fact_id": str(fact.id),
                "category": input.category,
                "subject": input.subject,
            },
        )

        contradiction_warning: ContradictionWarning | None = band_warning

        if check_contradictions and not is_exemplar and not new_fact_lost:
            # Contradiction detection: similarity 0.85-0.95 with different content
            # codex r11: skipped when new fact lost keyed resolution (inactive fact
            # must not trigger contradiction edges or domain compaction).
            # F086: exemplars also skip this — a same-label near-dupe already
            # confirmed above, and different-label pairs are distinct by design.
            if embedding is not None:
                # Codex r11 FIX 1: keep_both_ids excludes pairs either
                # resolver above already flagged KEEP-BOTH this learn — left
                # visible, this scan would re-match the same active pair and
                # re-run its own (non-idempotent) CONTRADICTION handling.
                safe_excludes = (
                    resolve_excludes + [fact.id] + ([routed_dupe_id] if routed_dupe_id else []) + keep_both_ids
                )
                if replacement_batch is not None:
                    replacement_batch.new = replacement.Note.read(fact)
                contradiction = await self._find_contradiction(
                    embedding,
                    fact.content,
                    safe_excludes,
                    session,
                    new_fact_id=fact.id,
                    new_event_date=input.event_date,
                    # The row, not the input: a late arrival was closed above.
                    new_interval=Interval(fact.valid_from, fact.valid_to),
                    **({"replacement_batch": replacement_batch} if replacement_batch is not None else {}),
                )
                if contradiction is not None:
                    contradiction_warning = contradiction
                    logger.info(
                        "Contradiction detected for fact %s: similar to %s (%.2f)",
                        fact.id,
                        contradiction.existing_fact_id,
                        contradiction.similarity,
                    )

            # Domain compaction check: emit event if too many facts in same category
            if input.category:
                await self._check_domain_threshold(input.category, session)

        # Built after the contradiction scan, which can deactivate the new fact.
        detail = self._to_detail(fact)
        if contradiction_warning is not None:
            detail.contradiction_warning = contradiction_warning
        return detail

    def _schedule_replacements(self, batch: replacement.Batch) -> None:
        if self._replacements_closed:
            return
        if len(self._replacement_tasks) >= _REPLACEMENT_MAX_PENDING:
            logger.info("Skipping replacement check because the queue is full")
            return
        task = asyncio.create_task(self._run_replacements(batch))
        self._replacement_tasks.add(task)
        task.add_done_callback(self._replacement_tasks.discard)

    async def close_replacements(self) -> None:
        """Stop accepting checks before cancelling both queued and running work."""
        self._replacements_closed = True
        tasks = tuple(self._replacement_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _replacement_budget_ok(self) -> bool:
        """Use the same hourly limit without taking slots from subject or key resolution."""
        cap = getattr(self._settings, "supersession_classifier_max_per_hour", 500)
        if not cap or cap <= 0:
            return True
        bucket = int(time.monotonic() // 3600)
        if self._replacement_bucket != bucket:
            self._replacement_bucket = bucket
            self._replacement_calls = 0
        if self._replacement_calls >= cap:
            return False
        self._replacement_calls += 1
        return True

    async def _run_replacements(self, batch: replacement.Batch) -> None:
        async with self._replacement_slots:
            await self._check_replacements(batch)

    async def _check_replacements(self, batch: replacement.Batch) -> None:
        """The save has committed and released its connection. Any failure keeps both facts."""
        new = batch.new
        try:
            if new is None or self._llm is None or self._settings.fact_replacement_mode != batch.mode:
                return
            if not self._replacement_budget_ok():
                return
            async with asyncio.timeout(_REPLACEMENT_TIMEOUT):
                model, decisions = await replacement.judge(
                    self._llm,
                    self._settings.background_model,
                    new,
                    batch.older,
                )
            if not decisions or self._settings.fact_replacement_mode == "off":
                return

            async with asyncio.timeout(_REPLACEMENT_DB_TIMEOUT), self.db.session() as session:
                # Never promote a watch-only batch to a write, including during a live setting change.
                apply = batch.mode == self._settings.fact_replacement_mode == "on"
                pairs = list(zip(batch.older, decisions, strict=True))
                targets = [old.id for old, decision in pairs if decision.replaces]
                locked = await self._lock_pair(session, new.id, *targets) if apply and targets else {}
                for old, decision in pairs:
                    action = "would_replace" if decision.replaces else "kept"
                    if apply and decision.replaces:
                        action = "skipped"
                        if (
                            self._matches_snapshot(locked.get(new.id), new)
                            and self._matches_snapshot(locked.get(old.id), old)
                            and await self.apply_supersession(new.id, old.id, session)
                        ):
                            action = "superseded"
                    await self._emit_event(
                        session,
                        "fact_replacement",
                        {
                            "old_id": str(old.id),
                            "new_id": str(new.id),
                            "model": model,
                            "mode": batch.mode,
                            "action": action,
                            **decision._asdict(),
                        },
                    )
                # A downgrade while acquiring locks or writing must also cancel the whole change.
                if apply and self._settings.fact_replacement_mode != "on":
                    return
                await session.commit()
        except TimeoutError:
            logger.warning("Replacement check timed out after save, keeping both facts")
        except Exception:
            logger.warning("Replacement check failed after save, keeping both facts", exc_info=True)

    @staticmethod
    def _matches_snapshot(row: Fact | None, note: replacement.Note) -> bool:
        return row is not None and row.active and row.superseded_by is None and replacement.Note.read(row) == note

    async def _find_contradiction(
        self,
        embedding: list[float],
        new_content: str,
        exclude_ids: list[UUID],
        session: AsyncSession,
        new_fact_id: UUID | None = None,
        new_event_date: date | None = None,
        new_interval: Interval | None = None,
        replacement_batch: replacement.Batch | None = None,
    ) -> ContradictionWarning | None:
        """Detect potential contradictions: similar embedding (0.85-0.95) but different content.

        A contradiction is when two facts talk about the same thing but say
        different things. High similarity means same topic; below dedup
        threshold means different content.

        F027: When LLM is available, classifies the pair to route to the
        correct action (UNRELATED/REFINEMENT/UPDATE/CONTRADICTION).

        F075: a fact dated differently from ``new_event_date`` is a separate
        event, never a candidate (the same guard _supersede_by_subject has).

        Flag S, with ``new_interval`` the new fact's interval after both
        resolvers ran: a fact whose interval shares no day with it coexists
        and is never a candidate, the rule both resolvers already apply.
        Filtered in the SQL, so a coexisting fact cannot take the single slot.
        """
        if not embedding:
            return None

        embedding_str = "[" + ",".join(str(float(v)) for v in embedding) + "]"

        new_interval = new_interval or Interval(None, None)
        exact_days = self._exact_days_on()
        columns = "id, content, event_date, valid_from, valid_to" if exact_days else "id, content"
        scan_limit = 5 if exact_days else 1
        # Move rules: different starts above the band were never confirmed as duplicates, so they are judged here.
        sim_max_clause = (
            "" if self._exact_days_on() else "AND 1 - (@vector <=> CAST(:embedding AS vector)) <= :sim_max"
        )
        params: dict = {
            "embedding": embedding_str,
            "agent_id": self.agent_id,
            "sim_min": (await vector_slot(session, self.agent_id)).cutoff(
                "contradiction_similarity_threshold", self.CONTRADICTION_SIMILARITY_MIN,
            ),
            "sim_max": self.CONTRADICTION_SIMILARITY_MAX,
            "new_event_date": new_event_date,
            "temporal": self._temporal_supersession_on(),
            "new_valid_from": new_interval.valid_from,
            "new_valid_to": new_interval.valid_to,
        }

        exclude_clause = ""
        if exclude_ids:
            placeholders = ", ".join(f":excl_{i}" for i in range(len(exclude_ids)))
            exclude_clause = f"AND id NOT IN ({placeholders})"
            for i, eid in enumerate(exclude_ids):
                params[f"excl_{i}"] = eid

        # Codex r19 (F086): self-issue the HNSW widening + iterative scan
        # (pgvector >= 0.8) so this band probe does not silently depend on
        # _find_duplicate having set it earlier in the same _learn transaction.
        # Its exemplar exclusion AND the narrow 0.85-0.95 band are both
        # post-applied to the approximate walk, so a wall of nearer
        # exemplar/out-of-band rows could otherwise empty a fixed horizon and
        # miss a genuine contradiction just below it.
        await set_local_ef_search(session, 100)
        # Codex r13 (F086): exemplar rows must NEVER be a contradiction CANDIDATE
        # (symmetric half of FIX 1). source IS DISTINCT FROM keeps NULL-source
        # normal facts in scope.
        # One nearest-neighbour scan. Only its original upper band can warn or lower confidence.
        # Keep the old source rules there, even for a source ineligible for the wider batch.
        wider = ""
        limit = scan_limit
        if replacement_batch is not None:
            columns = ", ".join(replacement.Note._fields)
            limit = 8
            wider = """
                OR (1 - (@vector <=> CAST(:embedding AS vector)) >= 0.5
                    AND superseded_by IS NULL
                    AND event_date IS NULL AND valid_to IS NULL
                    AND (source IS NULL OR source != ALL(CAST(:omit_sources AS text[]))))"""
            params["omit_sources"] = list(_REPLACEMENT_EXCLUDES)
        sql = (await vector_slot(session, self.agent_id, embedding)).statement(f"""
            SELECT {columns},
                   1 - (@vector <=> CAST(:embedding AS vector)) AS similarity
            FROM heart.facts
            WHERE agent_id = :agent_id
              AND active = true
              AND @vector IS NOT NULL
              AND source IS DISTINCT FROM 'exemplar_extractor'
              AND (1 - (@vector <=> CAST(:embedding AS vector)) > :sim_min {wider})
              {sim_max_clause}
              AND (CAST(:new_event_date AS date) IS NULL OR event_date IS NULL
                   OR event_date = CAST(:new_event_date AS date))
              AND NOT (CAST(:temporal AS boolean)
                       AND valid_from IS NOT NULL
                       AND CAST(:new_valid_from AS date) IS NOT NULL
                       AND (COALESCE(valid_to, DATE 'infinity') < CAST(:new_valid_from AS date)
                            OR COALESCE(CAST(:new_valid_to AS date), DATE 'infinity') < valid_from))
              {exclude_clause}
            ORDER BY @vector <=> CAST(:embedding AS vector)
            LIMIT {limit}
        """)

        result = await session.execute(sql, params)
        rows = result.all() if exact_days or replacement_batch is not None else []
        if replacement_batch is not None:
            for candidate in rows:
                if candidate.similarity > params["sim_min"] or candidate.id in replacement_batch.resolved:
                    continue
                if self.periods_differ(candidate.content, new_content, candidate, new_interval):
                    continue
                new = replacement_batch.new
                if new is None or self._pick_contradiction_winner(candidate, new) is not new:
                    continue
                if self._compare(candidate, new_interval, candidate.content, new_content) == "confirm":
                    replacement_batch.older.append(replacement.Note.read(candidate))
            rows = [r for r in rows if r.similarity > params["sim_min"]][:scan_limit]
        if exact_days:
            # A row naming a different event period is never a contradiction, so it must not
            # hide the next one: the nearest eligible row of a small batch is judged, once.
            row = next(
                (
                    r
                    for r in rows
                    if not self.periods_differ(r.content, new_content, r, new_interval)
                    and self._compare(r, new_interval, r.content, new_content)
                    in (
                        ("confirm", "adjudicate")
                        if r.similarity <= self.CONTRADICTION_SIMILARITY_MAX
                        else ("adjudicate",)
                    )
                ),
                None,
            )
            if (
                row is not None
                and self._temporal_supersession_on()
                and self._compare(row, new_interval, row.content, new_content) == "adjudicate"
            ):
                row = self._closest_start(rows, new_interval, new_content, row.valid_from > new_interval.valid_from)
        elif replacement_batch is not None:
            row = next(iter(rows), None)
        else:
            row = result.first()
        if row is None:
            return None
        verdict = self._compare(row, new_interval, row.content, new_content)  # moves on implies the period columns

        # F027: LLM classification for precise routing
        if self._llm is not None and new_fact_id is not None:
            # Two starts: judged in statement order, so a correction stored first is still NEW.
            swapped = None
            if verdict == "adjudicate":
                stored = await self._get_fact_orm(row.id, session)
                new_row = await self._get_fact_orm(new_fact_id, session)
                if stored is not None and new_row is not None and self._later_retraction(stored, new_row):
                    swapped = (new_row, stored)
            texts = (new_content, row.content) if swapped else (row.content, new_content)
            before = None  # what a correction verdict rests on: both rows as read before the judgment
            if self._exact_days_on():
                pair = swapped or tuple([await self._get_fact_orm(i, session) for i in (row.id, new_fact_id)])
                before = self._deferred_key(*pair) if None not in pair else ""
            classification = self._judged("scan", await self._classify_fact_pair(*texts))
            if classification is None and self._exact_days_on():  # no judgment: a correction is judged at sleep
                stored = await self._get_fact_orm(row.id, session)
                new_row = await self._get_fact_orm(new_fact_id, session)
                if stored is not None and new_row is not None:
                    await self._defer_correction(stored, new_row, session)
            raw_verdict = classification  # ``verdict`` is the date comparison, still read below
            refused = None  # the log action when a refusal below keeps both: flagged or unflagged
            if classification:
                relation = classification.get("relation", "")
                current = classification.get("current_fact", "")
                try:
                    conf = float(classification.get("confidence", 0.0))
                except (TypeError, ValueError):
                    # Same fail-open contract as _classify_dupe_in_band —
                    # malformed confidence falls through to the plain
                    # ContradictionWarning instead of raising mid-learn.
                    classification = None
                    conf = 0.0
                # codex P1 (round 3): low-confidence verdicts must not
                # route here either — a 0.1-confidence CONTRADICTION wrote
                # an edge + decremented the old fact, and a low-confidence
                # UNRELATED suppressed the warning entirely. Falling
                # through to the plain ContradictionWarning is the
                # conservative pre-classifier behavior. (UPDATE keeps its
                # stricter 0.8 gate below.)
                if classification is not None and (conf < 0.5 or self._invalid(conf, relation)):
                    classification = None
                if raw_verdict and not classification:
                    self._log_verdict("scan", raw_verdict, "discarded")

            if classification:
                if relation == "UNRELATED":
                    self._log_verdict("scan", classification, "discarded")
                    return None

                if relation == "CORRECTION" and self._exact_days_on():  # not validated: both stay, flagged and warned
                    old_fact = await self._get_fact_orm(row.id, session)
                    new_fact = await self._get_fact_orm(new_fact_id, session)
                    if swapped:
                        old_fact, new_fact = swapped
                    if old_fact is not None and new_fact is not None:
                        replaced = await self._apply_correction(classification, old_fact, new_fact, session, before)
                        if replaced is not False:  # None: a row changed during the judgment, nothing applied
                            self._log_verdict("scan", classification, "superseded" if replaced else "discarded")
                            return None
                        refused = "edge_written"  # flagged by _apply_correction

                if (
                    before is not None
                    and relation in ("UPDATE", "CONTRADICTION")
                    and not await self._unchanged(*pair, before, session)
                ):
                    self._log_verdict("scan", classification, "discarded")
                    return None

                if verdict == "adjudicate" and relation in ("UPDATE", "CONTRADICTION") and not self._unsure(conf):
                    old_fact = await self._get_fact_orm(row.id, session)
                    new_fact = await self._get_fact_orm(new_fact_id, session)
                    if old_fact is not None and new_fact is not None:
                        lost = await self._resolve_adjudicated(relation, old_fact, new_fact, session)
                        self._log_verdict("scan", classification, _adjudicated_action(relation, lost))
                        if relation == "UPDATE" and self._temporal_supersession_on():
                            await self._resolve_other_neighbour(rows, old_fact, new_fact, session)
                        return None

                if relation == "REFINEMENT":
                    await self._create_graph_edge(
                        new_fact_id,
                        row.id,
                        "fact",
                        "fact",
                        "refines",
                        0.8,
                        session,
                    )
                    self._log_verdict("scan", classification, "edge_written")
                    return None

                if relation == "UPDATE" and conf >= 0.8:
                    old_fact = await self._get_fact_orm(row.id, session) if current == "new" else None
                    # A dated row the new one does not displace stays: the plain warning below flags the pair.
                    if (
                        old_fact is not None
                        and self._exact_days_on()
                        and not self.may_displace(
                            old_fact, await self._get_fact_orm(new_fact_id, session) or new_interval
                        )
                    ):
                        current = ""
                        refused = "kept_both"
                    if current == "new":
                        # Supersede old fact
                        if old_fact:
                            old_fact.superseded_by = new_fact_id
                            mark_fact_inactive(old_fact, "superseded")
                            old_fact.confidence = max(
                                0.0, (1.0 if old_fact.confidence is None else old_fact.confidence) * 0.3
                            )
                        await self._create_graph_edge(
                            new_fact_id,
                            row.id,
                            "fact",
                            "fact",
                            "supersedes",
                            1.0,
                            session,
                        )
                        self._log_verdict("scan", classification, "superseded")
                        return None
                    if current == "old":
                        # Old is current: the new fact loses, with lineage.
                        if not await self.apply_supersession(row.id, new_fact_id, session):
                            logger.warning(
                                "F027: UPDATE/old for new fact %s refused by apply_supersession "
                                "(winner %s gone, inactive or superseded); both stay active",
                                new_fact_id,
                                row.id,
                            )
                            self._log_verdict("scan", classification, "kept_both")
                        else:
                            self._log_verdict("scan", classification, "superseded")
                        return None
                    # Unknown direction: fall through to the plain warning.

                if relation == "UPDATE" and conf < 0.8:
                    # Low confidence UPDATE — fall through to ContradictionWarning
                    pass

                if relation == "CONTRADICTION":
                    # P1 fix: set contradiction_of, create edge, reduce confidence
                    if new_fact_id:
                        new_fact = await self._get_fact_orm(new_fact_id, session)
                        if new_fact:
                            new_fact.contradiction_of = row.id
                    await self._create_graph_edge(
                        new_fact_id,
                        row.id,
                        "fact",
                        "fact",
                        "contradicts",
                        1.0,
                        session,
                    )
                    old_fact = await self._get_fact_orm(row.id, session)
                    if old_fact:
                        old_fact.confidence = max(
                            0.0, (1.0 if old_fact.confidence is None else old_fact.confidence) - 0.2
                        )
                    # Fall through to return ContradictionWarning

                # Reached only by CONTRADICTION, a refused CORRECTION or displacement, or an UPDATE below 0.8 or
                # without a direction.
                scan_action = refused or ("edge_written" if relation == "CONTRADICTION" else "discarded")
                self._log_verdict("scan", classification, scan_action)

        return ContradictionWarning(
            existing_fact_id=row.id,
            existing_content=row.content[:500],
            similarity=float(row.similarity),
            message=f"Potential contradiction detected (similarity {row.similarity:.2f}). "
            f"Existing fact: '{row.content[:100]}' — review and resolve.",
        )

    def _closest_start(self, rows: list, new: Interval, new_content: str, later: bool) -> Any:
        """S, the subjectless scan: of the batch's rows judged as moves against ``new`` (both starts known, unequal)
        on one side of its start (``later``), the one whose start is closest to it, not the nearest by cosine, so a
        move meets its neighbours on the timeline (Codex, before activation). None if that side has none."""
        side = [
            r
            for r in rows
            if not self.periods_differ(r.content, new_content, r, new)
            and self._compare(r, new, r.content, new_content) == "adjudicate"
            and (r.valid_from > new.valid_from) == later
        ]
        return min(side, key=lambda r: abs(r.valid_from - new.valid_from), default=None)

    async def _resolve_other_neighbour(self, rows: list, resolved: Fact, new: Fact, session: AsyncSession) -> None:
        """S, the subjectless scan: a move judged against the row on one side of its start also meets the nearest
        eligible row of the batch on the other side, judged and resolved the same way, so a late middle move leaves
        neither its predecessor nor its successor overlapping it (Codex #1070).
        shortcut: only a neighbour in the scan's batch (5 rows above 0.85) is found; upgrade if overlaps remain."""
        interval = Interval(new.valid_from, new.valid_to)
        other = self._closest_start(rows, interval, new.content, not resolved.valid_from > new.valid_from)
        if other is None or not self._key_budget_ok():
            return
        cls = self._judged("scan", await self._classify_fact_pair(other.content, new.content)) or {}
        try:
            conf = float(cls.get("confidence", 0.0))
        except (TypeError, ValueError):
            conf = float("nan")  # unsure: discarded below
        old = await self._get_fact_orm(other.id, session)
        if cls.get("relation") in ("UPDATE", "CONTRADICTION") and not self._unsure(conf) and old is not None:
            lost = await self._resolve_adjudicated(cls["relation"], old, new, session)
            self._log_verdict("scan", cls, _adjudicated_action(cls["relation"], lost))
        elif cls:
            self._log_verdict("scan", cls, "discarded")

    async def _check_domain_threshold(
        self,
        category: str,
        session: AsyncSession,
    ) -> None:
        """Emit event if active fact count in a category exceeds threshold.

        To avoid event spam (P1-1 fix), only emits when count first crosses
        the threshold or at every DOMAIN_COMPACTION_INTERVAL facts above it.
        """
        sql = text("""
            SELECT COUNT(*) AS cnt
            FROM heart.facts
            WHERE agent_id = :agent_id
              AND category = :category
              AND active = true
        """)
        result = await session.execute(sql, {"agent_id": self.agent_id, "category": category})
        count = result.scalar() or 0

        if count <= self.DOMAIN_COMPACTION_THRESHOLD:
            return

        # Only emit at threshold+1, threshold+1+interval, threshold+1+2*interval, ...
        excess = count - self.DOMAIN_COMPACTION_THRESHOLD
        if excess == 1 or excess % self.DOMAIN_COMPACTION_INTERVAL == 0:
            await self._emit_event(
                session,
                "fact_threshold_exceeded",
                {
                    "category": category,
                    "count": count,
                    "threshold": self.DOMAIN_COMPACTION_THRESHOLD,
                },
            )

    async def _supersede_by_subject(
        self,
        new_fact_id: UUID,
        subject: str,
        embedding: list[float],
        session: AsyncSession,
        new_content: str = "",
        new_event_date: date | None = None,
        exclude_ids: list[UUID] | None = None,
        keep_both_ids: list[UUID] | None = None,
        new_category: str | None = None,
        new_interval: Interval | None = None,
        resolved: set[UUID] | None = None,
    ) -> bool:
        """Supersede older facts with same subject AND similar content (006.2).

        Only supersedes when both conditions are met:
        1. Same subject (case-insensitive exact match)
        2. Cosine similarity > ``fact_supersession_threshold`` setting (default 0.80)

        Profile (tier-1) and non-profile facts never supersede each other:
        ``new_category`` keeps the candidates to the new fact's class (a fact
        with no category is non-profile). Otherwise a profile candidate would
        deactivate the identical technical fact the enumerative extractor
        stored, and that row's conflict-slot and entity keys would leave keyed
        retrieval with it; the other way round, a technical fact would
        deactivate a profile fact.

        F027: For ambiguous range (``fact_supersession_threshold``–``fact_native_cosine_threshold``,
        default 0.80–0.95) with LLM available, use classifier to disambiguate
        UNRELATED/REFINEMENT/UPDATE before superseding.

        Fail closed in that range: no LLM, a spent key-classifier budget, a
        failed or malformed classification, confidence below 0.5, an UPDATE
        below 0.8 or an unknown relation all keep both facts. Only the
        ``_SUBJECT_SUPERSESSION_CANDIDATES`` nearest same-subject facts are
        judged, and bucket subjects (``_SENTINEL_SUBJECTS``) are skipped.

        F075: when ``new_event_date`` is non-NULL and a candidate's
        ``event_date`` differs, skip supersession — same subject on different
        dates is a separate event (e.g., "API key obtained March 10" vs
        "API key obtained March 12"), not a supersession.

        This prevents "Nous version 0.2" from nuking "Nous uses PostgreSQL"
        while correctly superseding "Nous version 0.1".

        Codex r11 FIX 2: returns True when ``new_fact_id`` loses (statement-
        order resolution or a classifier UPDATE verdict favors the existing
        fact) and is now inactive — same contract as
        ``_resolve_key_conflicts`` — so ``_learn`` can gate the post-insert
        contradiction scan + domain threshold on this path too. The loop
        stops (returns immediately) once the new fact loses; an inactive
        fact must not go on to supersede further candidates.

        Codex r11 FIX 1: when ``keep_both_ids`` is provided, the id of any
        fact flagged KEEP-BOTH via ``_flag_contradiction_pair`` during this
        call is appended to it, so the caller can exclude it from a
        subsequent contradiction scan in the same learn.

        Flag S (``temporal_supersession_enabled``), with ``new_interval`` the
        new fact's ``valid_from``/``valid_to``: a candidate whose interval
        shares no day with it is skipped (the F075 skip, generalised). Once the
        classifier band has judged an UPDATE or CONTRADICTION, a later-starting
        new fact wins, and a new fact that started earlier is closed the day
        before the candidate starts, keeping both (the candidate goes to
        ``keep_both_ids``). Above the band nothing is judged, so the direction
        stays new-over-old, and the deactivation goes through
        ``apply_supersession``, which closes the old fact's open interval.
        """
        if subject.strip().lower() in _SENTINEL_SUBJECTS:
            return False
        new_interval = new_interval or Interval(None, None)
        excluded = set(exclude_ids or [])
        _supersession_threshold = self._settings.fact_supersession_threshold if self._settings else 0.80
        live = await vector_slot(session, self.agent_id, embedding)
        distance = live.orm(Fact).cosine_distance(embedding)
        conditions = [
            Fact.agent_id == self.agent_id,
            Fact.active == True,  # noqa: E712
            func.lower(Fact.subject) == subject.lower(),
            Fact.id != new_fact_id,
            # Codex r13 (F086): exemplar rows share subject=utterance[:200]
            # across labels by design — they must NEVER be a supersession
            # CANDIDATE (the symmetric half of FIX 1, which gated exemplar
            # INPUTS out). is_distinct_from keeps NULL-source normals in.
            Fact.source.is_distinct_from("exemplar_extractor"),
            distance < 1 - _supersession_threshold,
            (
                Fact.category.in_(_TIER1_CATEGORIES)
                if new_category in _TIER1_CATEGORIES
                else or_(Fact.category.is_(None), Fact.category.notin_(_TIER1_CATEGORIES))
            ),
        ]
        if excluded:
            conditions.append(Fact.id.notin_(excluded))
        if new_event_date is not None:
            conditions.append(or_(Fact.event_date.is_(None), Fact.event_date == new_event_date))
        # Only the nearest few candidates, served by the HNSW index.
        await set_local_ef_search(session, 100)
        result = await session.execute(
            select(Fact).where(*conditions).order_by(distance).limit(_SUBJECT_SUPERSESSION_CANDIDATES)
        )
        candidates = list(result.scalars().all())
        if self._exact_days_on() and _RETRACTION.search(new_content):
            # A correction restates the old start ("not on 2026-01-15"): the row starting that day is found by its
            # day and judged first, within the same five judgments. Two or more such rows: ambiguous, none is judged.
            def names_start(r: Fact) -> bool:
                return (start := period(r).valid_from) not in (None, new_interval.valid_from) and names_day(
                    new_content, start
                )

            isos, month_days = named_days(new_content)
            start_col = func.coalesce(Fact.valid_from, Fact.event_date)
            found = await session.execute(
                select(Fact)
                .where(
                    *conditions,
                    or_(start_col.in_(isos), func.to_char(start_col, "MM-DD").in_(month_days)),
                    start_col.is_distinct_from(new_interval.valid_from),
                )
                .order_by(distance)
                .limit(2)
            )
            named = [r for r in found.scalars().all() if names_start(r)]
            if len(named) == 1:
                candidates = [named[0], *(r for r in candidates if r.id != named[0].id)]
            elif named:
                logger.warning("Correction %s names a day more than one row starts on: none judged", new_fact_id)
                new_fact = await self._get_fact_orm(new_fact_id, session)
                if new_fact is not None:
                    await self._flag_contradiction_pair(named[0], new_fact, session)
                if keep_both_ids is not None:
                    keep_both_ids.extend(r.id for r in named)
                candidates = [r for r in candidates if not names_start(r)]
        judged = 0  # the budget counts classifier calls: a row skipped unjudged (a visit, a stay) spends none

        async def defer(old: Fact) -> None:  # exact-day dates: a correction no judge ruled on here is judged at sleep
            new_fact = await self._get_fact_orm(new_fact_id, session) if self._exact_days_on() else None
            if new_fact is not None:
                await self._defer_correction(old, new_fact, session)

        for old in candidates:
            # Audit S11: a fact the F377 tiebreaker (or the S3 band
            # classifier) just ruled DISTINCT must not be superseded —
            # at similarity > 0.95 this path skips LLM disambiguation
            # entirely, silently undoing the store-both verdict.
            if old.id in excluded:
                continue
            time_relation = self._time_relation(old, new_interval)
            # A stored span whose text retracts the new point's day: a correction stored before the claim it corrects.
            backfill = self._corrects_a_point(new_interval, old, old.content) and _retracts_at(
                old.content, [i for i, _ in day_mentions(old.content, new_interval.valid_from)]
            )
            point = backfill or self._corrects_a_point(old, new_interval, new_content)
            if time_relation == "coexist" and not point:
                continue  # S: intervals that share no day coexist (a point the new text corrects is judged)
            if self.periods_differ(old.content, new_content, old, new_interval):
                continue  # exact-day dates: a different event period, found here without the dedup probe
            verdict = self._compare(old, new_interval, old.content, new_content)
            if verdict == "independent" and not point:
                continue  # move rules: a visit or a stay beside a state, never judged against it
            # F075: skip supersession on date-disagreement.
            if new_event_date is not None and old.event_date is not None and new_event_date != old.event_date:
                continue
            if backfill:  # judged point first, only when the span was stated later; else both stay, flagged, unjudged
                new_fact = await self._get_fact_orm(new_fact_id, session)
                if new_fact is None or not self._later_retraction(old, new_fact):
                    if new_fact is not None:
                        await self._flag_contradiction_pair(old, new_fact, session)
                    if keep_both_ids is not None:
                        keep_both_ids.append(old.id)
                    continue
            if live.value(old) is not None:
                similarity = self._cosine_similarity(embedding, live.value(old))
                if similarity > _supersession_threshold:
                    if resolved is not None:
                        resolved.add(old.id)
                    # F027: LLM disambiguation for ambiguous range. Fail
                    # closed: without a confident verdict both facts stay.
                    # Move rules: different starts are judged at any similarity, never replaced unjudged.
                    judged_update = None  # a judged UPDATE that falls through to the shared supersede below
                    if similarity <= 0.95 or verdict != "confirm":
                        # Each judged candidate spends a slot from the same
                        # hourly pool the keyed resolver (R2) uses: up to
                        # _SUBJECT_SUPERSESSION_CANDIDATES per learn.
                        if self._llm is None or not new_content:
                            continue
                        if judged >= _SUBJECT_SUPERSESSION_CANDIDATES or not self._key_budget_ok():
                            await defer(old)
                            continue
                        judged += 1
                        # Two starts: judged in statement order, so a correction stored first is still NEW.
                        swapped = None
                        if verdict == "adjudicate" or backfill:
                            new_fact = await self._get_fact_orm(new_fact_id, session)
                            if new_fact is not None and self._later_retraction(old, new_fact):
                                swapped = new_fact
                        texts = (new_content, old.content) if swapped else (old.content, new_content)
                        before = None  # what a verdict rests on: both rows as read before the judgment
                        if self._exact_days_on():
                            new_fact = await self._get_fact_orm(new_fact_id, session)
                            pair = (new_fact, old) if swapped else (old, new_fact)
                            before = self._deferred_key(*pair) if new_fact is not None else ""
                        classification = self._judged("same_subject", await self._classify_fact_pair(*texts))
                        if not classification:
                            await defer(old)
                            continue
                        relation = classification.get("relation", "")
                        current = classification.get("current_fact", "")
                        try:
                            conf = float(classification.get("confidence", 0.0))
                        except (TypeError, ValueError):
                            self._log_verdict("same_subject", classification, "discarded")
                            continue
                        if conf < 0.5 or self._invalid(conf, relation):
                            self._log_verdict("same_subject", classification, "discarded")
                            continue
                        if relation == "UNRELATED":
                            self._log_verdict("same_subject", classification, "discarded")
                            continue  # Skip — not actually related
                        if relation == "CORRECTION" and self._exact_days_on():
                            new_fact = await self._get_fact_orm(new_fact_id, session)
                            action = "discarded"
                            if new_fact is not None:
                                action = "superseded"
                                pair = (new_fact, old) if swapped else (old, new_fact)
                                replaced = await self._apply_correction(classification, *pair, session, before)
                                if replaced is None:
                                    action = "discarded"  # a row changed during the judgment: nothing applied
                                elif not replaced:
                                    action = "edge_written"  # refused: both stay, flagged
                                    if keep_both_ids is not None:
                                        keep_both_ids.append(old.id)
                                elif swapped:  # the new row was the claim the stored correction retracts
                                    self._log_verdict("same_subject", classification, action)
                                    return True
                            self._log_verdict("same_subject", classification, action)
                            continue
                        if verdict == "independent":
                            self._log_verdict("same_subject", classification, "discarded")
                            continue  # a point beside a span: only a validated correction acts
                        if relation == "REFINEMENT":
                            await self._create_graph_edge(
                                new_fact_id,
                                old.id,
                                "fact",
                                "fact",
                                "refines",
                                0.8,
                                session,
                            )
                            self._log_verdict("same_subject", classification, "edge_written")
                            continue  # Keep both
                        if (
                            before is not None
                            and relation in ("UPDATE", "CONTRADICTION")
                            and not await self._unchanged(*pair, before, session)
                        ):
                            self._log_verdict("same_subject", classification, "discarded")
                            continue
                        if verdict == "adjudicate" and relation in ("UPDATE", "CONTRADICTION"):
                            new_fact = await self._get_fact_orm(new_fact_id, session)
                            if new_fact is None or self._unsure(conf):
                                self._log_verdict("same_subject", classification, "discarded")
                                continue  # an unsure verdict keeps both, and never orders them by date
                            lost = await self._resolve_adjudicated(relation, old, new_fact, session)
                            self._log_verdict("same_subject", classification, _adjudicated_action(relation, lost))
                            if lost is new_fact:
                                return True
                            if lost is None and keep_both_ids is not None:
                                keep_both_ids.append(old.id)
                            new_interval = Interval(new_fact.valid_from, new_fact.valid_to)
                            continue
                        if relation == "UPDATE":
                            if self._unsure(conf) or current not in ("new", "old"):
                                self._log_verdict("same_subject", classification, "discarded")
                                continue
                            if time_relation == "old_later":
                                new_interval = await self._late_arrival_by_id(new_fact_id, old, session, keep_both_ids)
                                self._log_verdict("same_subject", classification, "kept_both")
                                continue
                            # S: a later-starting new fact is current, whatever
                            # the classifier's direction.
                            if current == "old" and time_relation != "new_later":
                                # Old is current: the new fact loses, with lineage.
                                if await self.apply_supersession(old.id, new_fact_id, session):
                                    # Codex r11 FIX 2: new fact is now inactive —
                                    # stop scanning remaining candidates (an
                                    # inactive fact must not go on to supersede
                                    # others) and signal the loss to _learn.
                                    self._log_verdict("same_subject", classification, "superseded")
                                    return True
                                self._log_verdict("same_subject", classification, "kept_both")
                                continue
                            # UPDATE + current=="new" falls through to supersede. Switch off: main's line, logged
                            # before the shared supersede (which can still refuse under S); on, with its result.
                            if self._exact_days_on():
                                judged_update = classification
                            else:
                                self._log_verdict("same_subject", classification, "superseded")
                        elif relation == "CONTRADICTION":
                            # Gate-1 D1 (codex r10): the legacy path DOES
                            # have ordering data whenever it's actually
                            # present on the two rows (same-episode
                            # source_ordinal, or differing learned_at) —
                            # _pick_contradiction_winner resolves by
                            # statement order exactly like the keyed
                            # paths do. This is the ONLY write-time
                            # resolver when R2 is off (the prod default),
                            # so it must not discard ordering data it
                            # has. KEEP-BOTH+flag only when neither fact
                            # carries an ordering signal (the true
                            # unordered case — _pick_contradiction_winner
                            # returns None). The old fall-through silently
                            # superseded with a wrong-type 'supersedes'
                            # edge; this uses the same uniform primitive
                            # (apply_supersession) the keyed paths use.
                            if time_relation == "old_later":
                                new_interval = await self._late_arrival_by_id(new_fact_id, old, session, keep_both_ids)
                                self._log_verdict("same_subject", classification, "kept_both")
                                continue
                            new_fact = await self._get_fact_orm(new_fact_id, session)
                            if new_fact is None:
                                self._log_verdict("same_subject", classification, "discarded")
                            if new_fact is not None:
                                if time_relation == "new_later":
                                    winner = new_fact  # S: the later start is current
                                else:
                                    winner = self._pick_contradiction_winner(old, new_fact)
                                loser = None if winner is None else old if winner is new_fact else new_fact
                                if winner is None or not self.may_displace(loser, winner):
                                    await self._flag_contradiction_pair(old, new_fact, session)
                                    self._log_verdict("same_subject", classification, "edge_written")
                                    if keep_both_ids is not None:
                                        keep_both_ids.append(old.id)
                                else:
                                    ok = await self.apply_supersession(winner.id, loser.id, session)
                                    action = "superseded" if ok else "kept_both"
                                    self._log_verdict("same_subject", classification, action)
                                    if loser is new_fact:
                                        # Codex r11 FIX 2: new fact lost —
                                        # stop scanning, signal the loss.
                                        return True
                            continue  # keep scanning remaining candidates
                        else:
                            self._log_verdict("same_subject", classification, "discarded")
                            continue  # unknown relation: keep both

                    new_fact = await self._get_fact_orm(new_fact_id, session) if self._exact_days_on() else None
                    if new_fact is not None and not self.may_displace(old, new_fact):
                        if judged_update:
                            self._log_verdict("same_subject", judged_update, "kept_both")
                        if keep_both_ids is not None:
                            keep_both_ids.append(old.id)
                        continue  # a dated row this one does not displace stays (an UPDATE or unjudged: unflagged)
                    if self._temporal_supersession_on():
                        # S: through the shared primitive, which also closes
                        # the old fact's open interval when the new one
                        # starts later.
                        ok = await self.apply_supersession(new_fact_id, old.id, session)
                        if judged_update:
                            self._log_verdict("same_subject", judged_update, "superseded" if ok else "kept_both")
                        if ok:
                            logger.info(
                                "Superseded fact %s (subject=%s, sim=%.2f) by %s",
                                old.id,
                                subject,
                                similarity,
                                new_fact_id,
                            )
                        continue
                    if judged_update:
                        self._log_verdict("same_subject", judged_update, "superseded")
                    mark_fact_inactive(old, "superseded")
                    old.superseded_by = new_fact_id
                    # Mirror the column write with the graph edge so the
                    # supersession reaches the graph layer (densifier, adjacency
                    # boost, dashboards). Every other supersede branch already
                    # writes this edge; this subject-based path set the column
                    # only — the dominant cause of the 261 superseded_by vs 2
                    # supersedes-edge gap in the 2026-06-13 prod audit.
                    await self._create_graph_edge(
                        new_fact_id,
                        old.id,
                        "fact",
                        "fact",
                        "supersedes",
                        1.0,
                        session,
                    )
                    logger.info(
                        "Superseded fact %s (subject=%s, sim=%.2f) by %s",
                        old.id,
                        subject,
                        similarity,
                        new_fact_id,
                    )
        return False

    @staticmethod
    def _cosine_similarity(a: list[float], b: list[float]) -> float:
        """Cosine similarity between two embedding vectors."""
        dot = sum(x * y for x, y in zip(a, b))
        norm_a = sum(x * x for x in a) ** 0.5
        norm_b = sum(x * x for x in b) ** 0.5
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return dot / (norm_a * norm_b)

    async def _classify_dupe_in_band(
        self,
        dupe: Fact,
        similarity: float,
        input: FactInput,
        check_contradictions: bool,
    ) -> str | None:
        """Audit S3: route an above-dedup-threshold hit that falls inside the
        contradiction band (0.85-0.95) through the F027 classifier instead of
        blindly confirming it.

        With the operator threshold below the band (prod runs 0.80), a blind
        confirm swallows the band — conflicting facts reinforce the stale one.

        Returns a band action ("unrelated" | "refines" | "supersede_old" |
        "contradiction") when the new fact should be INSERTED, "duplicate"
        when a sub-band REFINEMENT is judged a paraphrase by the F377
        tiebreaker, or None when the dupe should be confirmed (similarity >=
        0.95 true duplicate, UPDATE where the old fact is current,
        low-confidence verdict, no LLM, spent budget or classifier failure).
        With exact-day dates a spent budget or a missing or malformed reply
        returns "deferred" for a candidate with other words (``_unjudged``).
        The caller confirms on "duplicate" and None, but hands the new fact's
        metadata to the dupe only on "duplicate" or similarity >= 0.95.
        """
        if input.source == OUTSIDE_REPORT_SOURCE:  # near a known fact: stored beside it, with no verdict on either
            return "unrelated" if similarity < self.CONTRADICTION_SIMILARITY_MAX else None
        # 1a (2026-06-13 audit): the caller (_find_duplicate) only returns hits
        # >= fact_native_cosine_threshold, so the lower bound is already
        # guaranteed — gating on CONTRADICTION_SIMILARITY_MIN (0.85) excluded the
        # [threshold, 0.85) range and blind-confirmed it (swallowing contradictions
        # at the prod 0.80 threshold). Classify every dedup hit below MAX; true
        # duplicates (>= MAX) still confirm. At the 0.95 default this is a no-op
        # (the caller only returns >= 0.95 hits → similarity < MAX is False).
        if not check_contradictions or self._llm is None or not (similarity < self.CONTRADICTION_SIMILARITY_MAX):
            return None
        # Cost cap: skip classification (fall open to confirm) when the hourly
        # Haiku budget is spent.
        if not self._band_budget_ok():
            return self._unjudged(dupe, input, "band_budget_spent")
        reply = await self._classify_fact_pair(dupe.content, input.content)
        classification = self._judged("band", reply)
        if not classification:
            return self._unjudged(dupe, input, "band_malformed" if reply else "band_missing")
        action = await self._band_action(classification, dupe, input, similarity)
        log_action = _BAND_LOG_ACTIONS.get(action, "discarded")
        if action == "supersede_old" and not self.may_displace(dupe, input):
            log_action = "kept_both"  # _apply_band_action refuses it with the same check
        self._log_verdict("band", classification, log_action)
        return action

    def _unjudged(self, dupe: Fact, input: FactInput, reason: str) -> str | None:
        """A band hit no judge ruled on (budget spent, reply missing or malformed). With exact-day dates a candidate
        that is not the same words (``_claim_tokens``) is kept as its own row, "deferred": nothing confirmed, no edge,
        no penalty, left to a later judgment. Otherwise None: confirmed, main's fall-open."""
        if self._exact_days_on() and _claim_tokens(dupe.content) != _claim_tokens(input.content):
            self._log_keep_both(reason, dupe.subject, input.subject)
            return "deferred"
        return None

    async def _band_action(self, classification: dict, dupe: Fact, input: FactInput, similarity: float) -> str | None:
        """Route one band verdict to the action _apply_band_action takes (None confirms)."""
        relation = classification.get("relation", "")
        current = classification.get("current_fact", "")
        try:
            conf = float(classification.get("confidence", 0.0))
        except (TypeError, ValueError):
            # Malformed confidence must land on the documented fail-open
            # path (confirm), not raise out of _learn mid-transaction.
            return None
        # codex P2 (round 2): a low-confidence verdict must not route — the
        # band default is confirm, and acting on a 0.1-confidence
        # CONTRADICTION inserts a fact, writes an edge, and decrements the
        # existing fact's confidence. UPDATE keeps the stricter 0.8 gate it
        # has always had (it deactivates a fact — the most destructive
        # action); the others gate at 0.5.
        if conf < 0.5 or self._invalid(conf, relation):
            return None
        # codex P1 (PR #519, round 2): in the EXTENDED range [threshold, 0.85) —
        # below the true contradiction band — the classifier has no DUPLICATE
        # verdict, so routing every REFINEMENT would INSERT a paraphrase and
        # defeat the operator's aggressive low-threshold dedup. But a real
        # state-change MUST still act: a CONTRADICTION (insert+edge+warn) and an
        # UPDATE that supersedes the stale fact ("API returns 200" -> "500", which
        # the classifier maps to UPDATE/current=new) — otherwise the current-state
        # change is swallowed onto the stale fact. Full routing applies inside
        # [0.85, 0.95). Below it, a confident UNRELATED is not a paraphrase:
        # insert. A REFINEMENT gets the binary F377 tiebreaker, which does have
        # a DUPLICATE verdict; "duplicate" tells the caller to confirm and hand
        # the metadata over. Everything else confirms without it.
        # shortcut: a CORRECTION (switch on) in the band is kept and flagged like a CONTRADICTION, never validated
        # here; route it to _apply_correction if band corrections are seen in the replay.
        if relation == "CORRECTION" and self._exact_days_on():
            return "contradiction"
        if similarity < self.CONTRADICTION_SIMILARITY_MIN:
            if relation == "CONTRADICTION":
                return "contradiction"
            if relation == "UPDATE" and current == "new" and conf >= 0.8:
                return "supersede_old"
            if relation == "UNRELATED":
                return "unrelated"
            if relation == "REFINEMENT":
                # A second Haiku call: it spends its own budget slot.
                if not self._band_budget_ok():
                    return self._unjudged(dupe, input, "band_budget_spent")
                distinct = await self.is_distinct_fact(dupe.content, input.content)
                if distinct is True:
                    return "refines"
                if distinct is False:
                    return "duplicate"
                return self._unjudged(dupe, input, "band_tiebreaker_no_verdict")
            return None
        if relation == "UNRELATED":
            return "unrelated"
        if relation == "REFINEMENT":
            return "refines"
        if relation == "UPDATE" and current == "new" and conf >= 0.8:
            return "supersede_old"
        if relation == "CONTRADICTION":
            return "contradiction"
        return None

    async def _apply_band_action(
        self,
        new_fact: Fact,
        dupe: Fact,
        action: str,
        similarity: float,
        session: AsyncSession,
    ) -> ContradictionWarning | None:
        """Apply a _classify_dupe_in_band verdict post-flush.

        Mirrors the F027 routing in _find_contradiction so the two band
        entry points (dedup hit vs post-insert scan) act identically.
        """
        if action == "refines":
            await self._create_graph_edge(
                new_fact.id,
                dupe.id,
                "fact",
                "fact",
                "refines",
                0.8,
                session,
            )
            return None
        if action == "supersede_old" and not self.may_displace(dupe, new_fact):
            return None  # a dated row this one does not displace stays; an UPDATE keeps both unflagged
        if action == "supersede_old":
            dupe.superseded_by = new_fact.id
            mark_fact_inactive(dupe, "superseded")
            dupe.confidence = max(0.0, (1.0 if dupe.confidence is None else dupe.confidence) * 0.3)
            await self._create_graph_edge(
                new_fact.id,
                dupe.id,
                "fact",
                "fact",
                "supersedes",
                1.0,
                session,
            )
            return None
        if action == "contradiction":
            new_fact.contradiction_of = dupe.id
            await self._create_graph_edge(
                new_fact.id,
                dupe.id,
                "fact",
                "fact",
                "contradicts",
                1.0,
                session,
            )
            dupe.confidence = max(0.0, (1.0 if dupe.confidence is None else dupe.confidence) - 0.2)
            return ContradictionWarning(
                existing_fact_id=dupe.id,
                existing_content=dupe.content[:500],
                similarity=similarity,
                message=(
                    f"Potential contradiction detected (similarity {similarity:.2f}). "
                    f"Existing fact: '{dupe.content[:100]}' — review and resolve."
                ),
            )
        return None  # "unrelated" — both facts stand, no link

    async def _confirm_duplicate(
        self,
        dupe: Fact,
        input: FactInput,
        session: AsyncSession,
        *,
        copy_metadata: bool = True,
    ) -> FactDetail:
        """Confirm an existing fact as the dedup outcome of a new candidate.

        Audit S3: merge event_date onto an undated duplicate — with temporal
        extraction on, a dated candidate colliding with an older undated
        paraphrase was silently de-dated (the F075 bypass requires BOTH sides
        non-null, and plain _confirm never copied the date).

        codex r11 — dedup-confirm must not discard adjudication metadata;
        fill-if-empty only (never overwrite existing non-NULL values).

        ``copy_metadata=False`` (an in-band hit nobody judged a duplicate)
        only increments ``confirmation_count``: the candidate's date, keys,
        entity rows, ordinal and override flag may describe a different fact.
        """
        if input.source == OUTSIDE_REPORT_SOURCE:
            return self._to_detail(dupe)  # known already: the fact there is left exactly as it is
        if not copy_metadata:
            return await self._confirm(dupe.id, session)
        # 097: the date and its interval move together, and only onto a dupe
        # with neither: a dupe that carries a span keeps it, never gaining a
        # one-day event_date that contradicts it. An interval-only input (a
        # span or a state, flag W) fills the same way, with no event_date.
        # FactInput's validator gives every event_date its interval, so
        # valid_from is set whenever either is.
        # Exact-day dates: never onto a row whose text names a period outside the input's dates (a February stay
        # is not stamped with a May move's start).
        copy_dates = (
            input.valid_from is not None
            and dupe.event_date is None
            and dupe.valid_from is None
            and not self.periods_differ(dupe.content, input.content, dupe, input)
        )
        if copy_dates and self._exact_days_on():
            # Another write may date or retire the dupe meanwhile (Codex round-6 answers, item 2): the day the copy
            # writes, then the row, read fresh. It waits for the day, as the insert in ``_learn`` does. A failed wait
            # (a lock timeout, or this transaction a deadlock's victim) undoes only itself, in a savepoint: no copy.
            dupe_id = dupe.id
            try:
                async with session.begin_nested():
                    await self._lock_days(session, input)
                    await self._lock_pair(session, dupe_id)
                copy_dates = (
                    dupe.active is not False
                    and dupe.superseded_by is None
                    and dupe.event_date is None
                    and dupe.valid_from is None
                )
            except Exception:
                logger.warning("Date copy onto %s: its locks failed, no date copied", dupe_id, exc_info=True)
                copy_dates = False
                try:
                    await session.refresh(dupe)
                except Exception:  # the savepoint may have expired it; a failed refresh must not cost the confirm
                    logger.warning("Refresh of %s after a failed date copy failed", dupe_id, exc_info=True)
        if copy_dates:
            dupe.event_date = input.event_date
            dupe.event_date_classified_at = input.event_date_classified_at or datetime.now(UTC)
            dupe.valid_from = input.valid_from
            dupe.valid_to = input.valid_to
        # Fill subject_key + attribute_key as a PAIR — only when both input
        # keys are present and both row keys are NULL (avoids half-keyed rows).
        if (
            input.subject_key is not None
            and input.attribute_key is not None
            and dupe.subject_key is None
            and dupe.attribute_key is None
        ):
            dupe.subject_key = input.subject_key
            dupe.attribute_key = input.attribute_key
        # R3.1 (F085): backfill entity-key rows onto a dupe that hasn't been
        # entity-extracted yet. MUST be conflict-tolerant (review db-P2-2):
        # phase_seed writes subject-key rows WITHOUT stamping
        # entity_keys_extracted_at, so a live dedup-confirm on a
        # seeded-but-not-yet-extracted fact would PK-collide on a plain
        # session.add and abort the whole learn txn. Postgres-only construct
        # (pg_insert.on_conflict_do_nothing) — guarded the same way the W-8
        # advisory lock above gates on dialect.name, so the SQLite unit path
        # never reaches it.
        # codex P2 round 16: gate widened to fire on subject_key alone too
        # (mirrors _learn's identical widening) — a direct dedup-confirming
        # FactInput carrying only subject_key previously backfilled nothing.
        if (
            (input.subject_key or input.entity_keys)
            and dupe.entity_keys_extracted_at is None
            and session.bind is not None
            and session.bind.dialect.name == "postgresql"
        ):
            seen_dupe_keys: set[str] = set()
            max_keys = self._settings.entity_keys_max_per_fact if self._settings else 8
            min_chars = self._settings.entity_key_min_chars if self._settings else 3
            # codex P2 round 6: iterate the FULL list and filter BEFORE
            # capping — mirrors _learn's loop exactly. The previous
            # `input.entity_keys[:max_keys]` sliced the raw list before
            # normalize/stop-policy/dedup, so junk candidates ("1876", "red")
            # occupying early slots could crowd out valid keys past the cap
            # position even though those junk keys never insert a row.
            # codex P2 round 16: subject key unioned FIRST, mirrors _learn.
            for raw_key in (input.subject_key, *input.entity_keys):
                if raw_key is None:
                    continue
                nk = normalize_key(raw_key)
                # codex P2 round 4: mirrors the _learn stop-policy gate above
                # — same bypass-the-extractor risk applies to the dedup-confirm
                # path.
                if nk and nk not in seen_dupe_keys and is_keyable_entity(nk, min_chars=min_chars):
                    seen_dupe_keys.add(nk)
                    await session.execute(
                        pg_insert(FactEntityKey)
                        .values(fact_id=dupe.id, entity_key=nk, agent_id=self.agent_id)
                        .on_conflict_do_nothing()
                    )
                if len(seen_dupe_keys) >= max_keys:
                    break
            # codex P2 (+ round 3 gen-counter, round 5 per-call finally):
            # mirrors the _learn invalidation above — same still-open-
            # transaction race applies here.
            self._entity_vocab_cache = None
            self._entity_vocab_gen += 1

        # codex P2 round 9: stamping is independent of whether entity_keys
        # was non-empty (mirrors _learn's restructure — see its comment for
        # the full tri-state rationale) and independent of the postgres-only
        # dialect guard above (that guard is for the pg_insert entity-row
        # backfill construct; a plain attribute assignment works on any
        # dialect). Still fill-if-empty: never overwrite an already-stamped
        # dupe's watermark.
        if dupe.entity_keys_extracted_at is None and input.entity_extraction_complete:
            dupe.entity_keys_extracted_at = datetime.now(UTC)
        # Fill source_ordinal when the row has none and input provides one.
        if input.source_ordinal is not None and dupe.source_ordinal is None:
            dupe.source_ordinal = input.source_ordinal
        # Upgrade overrides_prior: True is sticky — never downgrade.
        if input.overrides_prior and not dupe.overrides_prior:
            dupe.overrides_prior = True
        return await self._confirm(dupe.id, session)

    async def _find_exemplar_exact_dupe(self, content: str, session: AsyncSession) -> Fact | None:
        """Codex r16 (F086): EXACT-content dedup probe for exemplar inputs.

        Exemplar dedup is NOT cosine. The only duplicates worth collapsing are
        byte-identical repeats — chunk-overlap copies and resample re-ingests of
        the very same ``utterance\\nlabel`` string. Two *similar but distinct*
        same-label utterances must NEVER collapse regardless of how
        ``fact_native_cosine_threshold`` is tuned, because corpus diversity is
        exactly what the kNN read leg depends on. Agent- and source-scoped,
        active rows only.
        """
        result = await session.execute(
            select(Fact)
            .where(
                Fact.agent_id == self.agent_id,
                Fact.source == "exemplar_extractor",
                Fact.active == True,  # noqa: E712
                Fact.content == content,
            )
            .limit(1)
        )
        return result.scalars().first()

    async def _find_duplicate(
        self,
        embedding: list[float],
        exclude_ids: list[UUID],
        session: AsyncSession,
        candidate_event_date: date | None = None,
        prefer_slot: tuple[str, str] | None = None,
        probed_ids: list[UUID] | None = None,
        tier1_only: bool = False,
        outside: bool = False,
        candidate_interval: HasInterval | None = None,
        coexist_ids: list[UUID] | None = None,
        candidate_text: str | None = None,
        period_ids: list[UUID] | None = None,
    ) -> tuple[Fact, float] | None:
        """Find a near-duplicate fact by cosine similarity > threshold.

        A row whose interval shares no day with ``candidate_interval``, where
        at least one side is a span (``interval_relation`` "coexist", e.g. the
        same stay in April and in July, or a July day outside an April stay),
        is a distinct fact, never a duplicate: it is dropped before choosing,
        and its id goes into ``coexist_ids`` so admission's novelty scan can
        leave it out too. Two one-day events are left to F075 as before.
        With exact-day dates a row whose text names a different event period than
        ``candidate_text`` (``periods_differ``) is dropped the same way, and
        its id also goes into ``period_ids``, for conflict resolution.

        An ``outside_report`` row is a candidate only for an input of that
        source (``outside``): folded into it, what anybody else states would
        be kept in the words of an outside page.

        ``tier1_only`` (set by ``_learn`` for a person/preference/rule input)
        limits the candidates to tier-1 facts, in the WHERE for the same reason
        as the exemplar exclusion below: a profile fact folded into an
        identical technical fact (the enumerative extractor stores the same
        statement as technical) is lost from the profile.

        Returns ``(fact, similarity)`` so the caller can band-route the hit
        (audit S3), or None when nothing clears the threshold.

        Threshold is `Settings.fact_native_cosine_threshold` (default 0.95;
        F056 #377 made this env-tunable via NOUS_FACT_NATIVE_COSINE_THRESHOLD
        because the dedup eval showed 0.95 misses all semantic paraphrases).

        Audit S10: the query is a plain ``ORDER BY distance LIMIT 20`` so the
        HNSW index serves it — the previous compound ORDER BY (date-match
        first) forced a sequential scan over every active fact on every
        learn. Threshold and the F075 date preference are applied in Python
        over the top-20 instead.

        F075 (codex PR #461 P2): when ``candidate_event_date`` is provided,
        prefer above-threshold matches with the same event_date (NULL == NULL
        counts as same) over nearer different-date hits. Without this
        preference, a March-10 candidate could see a March-12 fact as the top
        vector hit, trigger the F075 bypass, and silently insert a duplicate
        of an already-stored March-10 fact lurking just below it.
        NOTE (review): the date preference now only sees the top-20 nearest
        rows — a same-date duplicate ranked 21+ by cosine is invisible to it.
        That horizon is the price of HNSW-servability; 20 comfortably covers
        any realistic above-threshold cluster (the old SQL date-first ordering
        saw ALL above-threshold rows but could never use the index).

        Codex r7: this method picks ONE candidate from the above-threshold
        set — the Gate-1 D2 same-slot guard in ``_learn`` can only route what
        THIS selector surfaces, so a cross-slot near-duplicate (closer in
        embedding space, but from an unrelated conflict slot) could mask a
        genuine same-slot value-variant sitting just below it, letting the
        legacy blind-confirm swallow the correction before R2 ever saw it.
        ``_learn`` passes ``prefer_slot`` ONLY when the D2 guard could
        actually fire (check_contradictions + routing flag + input
        both-keyed); every other caller passes ``None`` and is
        byte-identical to before. When set, above-threshold candidates
        matching ``(subject_key, attribute_key) == prefer_slot`` are
        preferred; the EXISTING F075 date-preference logic then runs within
        that narrower subset unchanged. When no same-slot candidate exists,
        selection falls back to today's behavior exactly.

        Codex r9: F075's date-match preference OUTRANKS r7's same-slot
        narrowing. A same-date above-threshold candidate means "this exact
        event is already stored," regardless of which conflict slot it sits
        in (e.g. a pre-migration duplicate that is unkeyed or mis-keyed) —
        that identity claim outranks slot identity. Applying slot narrowing
        first could pick a same-slot-but-DIFFERENT-date row, trip the F075
        distinct-event bypass in ``_learn``, and INSERT a duplicate of the
        very row that should have been confirmed. Slot narrowing therefore
        only decides among candidates when no row can claim the same event.

        Codex r10: ``probed_ids``, when passed, is populated (via
        ``.extend()``) with the ids of EVERY row in the above-threshold set
        — not just the one ``chosen`` — so ``_learn`` can fold them all into
        the admission novelty exclusion when D2 routing fires. r7's slot
        narrowing can leave a closer, above-threshold, cross-slot row
        un-selected but still active; that row is exactly as close to the
        candidate as the routed dupe (both cleared the dedup threshold), so
        it is equally non-novel context for admission's purposes even though
        it lost the slot-preference tiebreak. Every other caller passes
        ``None`` and is unaffected."""
        embedding_str = "[" + ",".join(str(float(v)) for v in embedding) + "]"

        # Build exclude clause (P1-2)
        exclude_clause = ""
        threshold = float(self._settings.fact_native_cosine_threshold) if self._settings is not None else 0.95
        params: dict = {
            "embedding": embedding_str,
            "agent_id": self.agent_id,
        }
        if exclude_ids:
            placeholders = ", ".join(f":excl_{i}" for i in range(len(exclude_ids)))
            exclude_clause = f"AND id NOT IN ({placeholders})"
            for i, eid in enumerate(exclude_ids):
                params[f"excl_{i}"] = eid
        category_clause = ""
        if tier1_only:
            category_clause = "AND category = ANY(CAST(:tier1 AS text[]))"
            params["tier1"] = list(_TIER1_CATEGORIES)
        outside_clause = "" if outside else f"AND source IS DISTINCT FROM '{OUTSIDE_REPORT_SOURCE}'"

        # codex P2 (2026-06-09) + Codex r19 (F086): pgvector applies the
        # agent_id/active/source filters AFTER the approximate candidate walk,
        # so a wall of nearer rows (e.g. the exemplar corpus excluded at the SQL
        # level below) could otherwise exhaust a fixed horizon and hide a
        # genuine normal duplicate under it. set_local_ef_search issues
        # ef_search=100 (5x the LIMIT) AND `hnsw.iterative_scan = strict_order`
        # (pgvector >= 0.8, added in #495): the scan continues past filtered-out
        # tuples in exact distance order until the LIMIT is satisfied (bounded by
        # hnsw.max_scan_tuples), so the exemplar exclusion below can no longer
        # starve the horizon. On pgvector < 0.8 only the ef_search margin applies
        # (the iterative_scan SET is absorbed by a savepoint).
        await set_local_ef_search(session, 100)
        # Codex r16 (F086): exclude exemplar rows AT THE SQL LEVEL. This method
        # is the non-exemplar write-path dedup only (exemplar inputs take the
        # exact-content probe, never cosine), so an exemplar row must never be a
        # candidate. Doing it in the WHERE — not a Python post-filter over the
        # LIMIT-20 ANN horizon — means 20+ nearer exemplars can no longer starve
        # the horizon and hide a genuine normal duplicate below it. IS DISTINCT
        # FROM keeps NULL-source rows.
        exact_days = self._exact_days_on()
        content_col = "content, " if exact_days else ""
        sql = (await vector_slot(session, self.agent_id, embedding)).statement(f"""
            SELECT id, {content_col}event_date, valid_from, valid_to, subject_key, attribute_key,
                   1 - (@vector <=> CAST(:embedding AS vector)) AS similarity
            FROM heart.facts
            WHERE agent_id = :agent_id
              AND active = true
              AND @vector IS NOT NULL
              AND source IS DISTINCT FROM 'exemplar_extractor'
              {exclude_clause}
              {category_clause}
              {outside_clause}
            ORDER BY @vector <=> CAST(:embedding AS vector)
            LIMIT 20
        """)

        result = await session.execute(sql, params)
        above = [r for r in result.all() if float(r.similarity) > threshold]
        if not above:
            return None
        if probed_ids is not None:
            probed_ids.extend(r.id for r in above)
        if candidate_interval is not None:
            # Spans only: two one-day events keep F075's post-selection event_date check in _learn.
            periods = (
                {r.id for r in above if self.periods_differ(r.content, candidate_text, r, candidate_interval)}
                if exact_days
                else set()
            )
            if period_ids is not None:
                period_ids.extend(periods)
            coexisting = periods | {
                r.id
                for r in above
                if (is_span(r) or is_span(candidate_interval)) and interval_relation(r, candidate_interval) == "coexist"
            }
            # Move rules: never confirmed automatically, but kept visible to the resolvers (not in period_ids).
            if exact_days:  # content is selected only then
                coexisting |= {
                    r.id
                    for r in above
                    if self._compare(r, candidate_interval, r.content, candidate_text) != "confirm"
                    and not restates(r, candidate_interval, r.content, candidate_text)
                }
            if coexist_ids is not None:
                coexist_ids.extend(coexisting)
            above = [r for r in above if r.id not in coexisting]
            if not above:
                return None

        # Codex r9: check for a same-date match across the FULL above-threshold
        # set BEFORE any slot narrowing — a date match wins outright and skips
        # narrowing entirely (see docstring precedence).
        date_match = next((r for r in above if r.event_date == candidate_event_date), None)
        if candidate_event_date is not None and date_match is not None:
            chosen = date_match
        else:
            # Codex r7: restrict to same-slot candidates first when requested
            # and any exist among the above-threshold set; otherwise fall
            # back to the full set exactly as before prefer_slot existed.
            candidates = above
            if prefer_slot is not None:
                same_slot = [r for r in above if (r.subject_key, r.attribute_key) == prefer_slot]
                if same_slot:
                    # Codex r11 FIX 3: r9's date-match preference above only
                    # fires when candidate_event_date is not None, so an
                    # UNDATED candidate never benefited from it — a same-slot
                    # row that stakes out a SPECIFIC date the candidate
                    # cannot confirm (row dated, candidate undated) could
                    # still be preferred here and mask a genuine NULL==NULL
                    # duplicate sitting elsewhere (unkeyed/legacy/different
                    # slot) in the full above-threshold set. A same-slot row
                    # with NO date is always a safe narrowing target (unknown
                    # — benefit of the doubt); one whose date actually
                    # matches the candidate's is trivially safe too. Only
                    # when NEITHER holds for any same-slot row do we widen to
                    # the full set looking for a date-compatible row before
                    # falling back to legacy (unfiltered) slot narrowing.
                    date_compatible_same_slot = [
                        r for r in same_slot if r.event_date is None or r.event_date == candidate_event_date
                    ]
                    if date_compatible_same_slot:
                        candidates = date_compatible_same_slot
                    else:
                        full_compatible = next(
                            (r for r in above if r.event_date is None or r.event_date == candidate_event_date),
                            None,
                        )
                        candidates = [full_compatible] if full_compatible is not None else same_slot

            # F075 date preference in Python (rows are distance-ordered, so
            # the first date-match is the nearest one; None == None is a
            # match — meaningful here for an undated input against a
            # narrowed same-slot subset).
            chosen = next(
                (r for r in candidates if r.event_date == candidate_event_date),
                candidates[0],
            )

        # Fetch the ORM object
        fact_result = await session.execute(select(Fact).where(Fact.id == chosen.id))
        fact = fact_result.scalars().first()
        if fact is None:
            return None
        return fact, float(chosen.similarity)

    async def _find_max_similarity(
        self,
        embedding: list[float],
        exclude_ids: list[UUID],
        session: AsyncSession,
        tier1_only: bool = False,
        outside: bool = False,
    ) -> float | None:
        """Find highest cosine similarity to any existing active fact.

        Used by the admission controller for NOVELTY scoring only (single
        caller). Codex r17 (F086): exemplar rows are excluded from the scan — a
        near ``utterance\\nlabel`` row would otherwise drive a genuine
        conversational fact's novelty to ~0 and let admission REJECT it (not
        just nudge the weighted term). This is the 7th and final exemplar
        isolation touchpoint; exemplar inputs themselves bypass admission
        scoring, so the exclusion only ever changes a NON-exemplar input's
        novelty.

        Returns None when there is no embedding: the novelty is unknown and
        admission scores it 0.5. Returns 0.0 when the scan finds no comparable
        active fact (an empty agent, every fact excluded, or an empty tier-1
        pool): nothing similar exists, so admission scores novelty 1.0. Scoring
        that case 0.5 rejected a new agent's low-confidence first fact, which
        left the agent empty for the next one too.

        ``tier1_only`` (a person/preference/rule input) scans tier-1 facts
        only, matching ``_find_duplicate``: a profile fact that dedup kept
        apart from an identical technical fact must not then be rejected
        because that technical fact zeroes its novelty. ``outside`` is
        ``_find_duplicate``'s, for the same reason.
        """
        if not embedding:
            return None

        embedding_str = "[" + ",".join(str(float(v)) for v in embedding) + "]"
        params: dict = {"embedding": embedding_str, "agent_id": self.agent_id}

        exclude_clause = ""
        if exclude_ids:
            placeholders = ", ".join(f":excl_{i}" for i in range(len(exclude_ids)))
            exclude_clause = f"AND id NOT IN ({placeholders})"
            for i, eid in enumerate(exclude_ids):
                params[f"excl_{i}"] = eid
        category_clause = ""
        if tier1_only:
            category_clause = "AND category = ANY(CAST(:tier1 AS text[]))"
            params["tier1"] = list(_TIER1_CATEGORIES)
        outside_clause = "" if outside else f"AND source IS DISTINCT FROM '{OUTSIDE_REPORT_SOURCE}'"

        # Codex r19 (F086): self-issue the HNSW widening + iterative scan so this
        # novelty probe does not depend on _find_duplicate having run earlier in
        # the same transaction. The `source IS DISTINCT FROM 'exemplar_extractor'`
        # filter is post-applied to the approximate walk; without iterative_scan a
        # wall of nearer exemplar rows could empty a fixed horizon and hide the
        # true nearest normal neighbor, mis-scoring novelty (admission could then
        # over-admit a real duplicate as "novel"). set_local_ef_search issues
        # `hnsw.iterative_scan = strict_order` (pgvector >= 0.8) which keeps
        # scanning past filtered tuples until the LIMIT is satisfied.
        await set_local_ef_search(session, 100)
        sql = (await vector_slot(session, self.agent_id, embedding)).statement(f"""
            SELECT 1 - (@vector <=> CAST(:embedding AS vector)) AS similarity
            FROM heart.facts
            WHERE agent_id = :agent_id
              AND active = true
              AND @vector IS NOT NULL
              AND source IS DISTINCT FROM 'exemplar_extractor'
              {exclude_clause}
              {category_clause}
              {outside_clause}
            ORDER BY @vector <=> CAST(:embedding AS vector)
            LIMIT 1
        """)

        result = await session.execute(sql, params)
        row = result.first()
        return float(row.similarity) if row else 0.0

    async def _get_source_text(
        self,
        fact_input: FactInput,
        session: AsyncSession,
    ) -> str | None:
        """Retrieve source text for ROUGE-L grounding check.

        Priority: FactInput.source_text > Episode.transcript > Episode.summary.
        F025 P2-E: source_text passthrough avoids grounding against lossy summary.
        """
        # F025 P2-E: Use passed-through transcript if available
        if fact_input.source_text:
            return fact_input.source_text

        if not fact_input.source_episode_id:
            return None

        # Scoped by agent_id, like _get_fact_orm — another agent's
        # transcript is never grounding text here.
        result = await session.execute(
            select(Episode).where(Episode.id == fact_input.source_episode_id).where(Episode.agent_id == self.agent_id)
        )
        episode = result.scalars().first()
        if not episode:
            return None

        # F025 P3-C: Prefer persisted transcript over lossy summary
        if episode.transcript:
            return episode.transcript
        if episode.summary:
            return episode.summary

        return None

    # ------------------------------------------------------------------
    # confirm()
    # ------------------------------------------------------------------

    async def confirm(self, fact_id: UUID, session: AsyncSession | None = None) -> FactDetail:
        """Confirm a fact is still true."""
        if session is None:
            async with self.db.session() as session:
                result = await self._confirm(fact_id, session)
                await session.commit()
                return result
        return await self._confirm(fact_id, session)

    async def _confirm(self, fact_id: UUID, session: AsyncSession) -> FactDetail:
        await self._lock_agent(session)  # exact-day dates: the agent's writers one at a time
        # Flush first: a caller (_confirm_duplicate) may hold unflushed changes the refresh below would discard.
        await session.flush()
        # One atomic, NULL-safe (P2-9) UPDATE: a read-modify-write lost increments under concurrent confirms.
        await session.execute(
            update(Fact)
            .where(Fact.agent_id == self.agent_id, Fact.id == fact_id)
            .values(
                confirmation_count=func.coalesce(Fact.confirmation_count, 0) + 1,
                last_confirmed=datetime.now(UTC),
            )
            .execution_options(synchronize_session=False)  # the refresh below syncs the session
        )
        fact = await self._get_fact_orm(fact_id, session)
        if fact is None:
            raise ValueError(f"Fact {fact_id} not found")
        await session.refresh(fact)

        await self._emit_event(
            session,
            "fact_confirmed",
            {
                "fact_id": str(fact_id),
                "confirmation_count": fact.confirmation_count,
            },
        )

        return self._to_detail(fact)

    # ------------------------------------------------------------------
    # supersede()
    # ------------------------------------------------------------------

    async def supersede(
        self,
        old_fact_id: UUID,
        new_fact: FactInput,
        session: AsyncSession | None = None,
        *,
        reason: FactDeactivationReason = "superseded",
    ) -> FactDetail:
        """Replace a fact with a newer version. ``reason`` is recorded on the old row."""
        if session is None:
            async with self.db.session() as session:
                result = await self._supersede(old_fact_id, new_fact, session, reason=reason)
                await session.commit()
                # codex P2 round 13: _supersede's inherit_conflict_slot_keys
                # call can write new entity-key rows within THIS commit —
                # invalidate post-commit so entity_key_vocabulary() doesn't
                # serve a stale vocab for the rest of the TTL (mirrors
                # learn()'s own finally-block invalidation).
                self.invalidate_entity_vocab()
                return result
        # Injected-session callers own their own commit point (same contract
        # as learn()) — no place here to re-invalidate post-commit.
        return await self._supersede(old_fact_id, new_fact, session, reason=reason)

    async def _supersede(
        self,
        old_fact_id: UUID,
        new_fact: FactInput,
        session: AsyncSession,
        *,
        reason: FactDeactivationReason = "superseded",
    ) -> FactDetail:
        await self._lock_agent(session)  # exact-day dates: the agent's writers one at a time
        # Verify old fact exists
        old_fact = await self._get_fact_orm(old_fact_id, session)
        if old_fact is None:
            raise ValueError(f"Fact {old_fact_id} not found")
        if self._exact_days_on():
            old_fact = await self._live_target(old_fact_id, session)

        # F023: Bypass admission gate for intentional replacements
        bypass_input = new_fact.model_copy(update={"source": "supersede"})
        new_detail = await self._learn(bypass_input, [old_fact_id], False, session)
        if isinstance(new_detail, FactRejected):
            raise RuntimeError("Supersede bypass failed — admission should not reject bypassed sources")

        # codex P2 round 11: callers like sleep_handler._handle_updates_prefix
        # supersede with a bare FactInput (no subject_key/entity_keys) — the
        # replacement would otherwise permanently lose exact-key recall for
        # the conflict slot the deactivated old_fact occupied. Reuses the
        # same helper the F031/F027 merge sites use; it no-ops the
        # subject_key/attribute_key copy when new_fact already carries its
        # own subject_key (a keyed caller wins over inheritance).
        await self.inherit_conflict_slot_keys(new_detail.id, [old_fact_id], session)

        # Update old fact
        old_fact.superseded_by = new_detail.id
        mark_fact_inactive(old_fact, reason)
        await session.flush()

        # F022: Bridge — also create graph edge
        await self._create_graph_edge(new_detail.id, old_fact_id, "fact", "fact", "supersedes", 1.0, session)

        await self._emit_event(
            session,
            "fact_superseded",
            {
                "old_fact_id": str(old_fact_id),
                "new_fact_id": str(new_detail.id),
            },
        )

        return new_detail

    # ------------------------------------------------------------------
    # apply_supersession()
    # ------------------------------------------------------------------

    async def apply_supersession(
        self,
        winner_id: UUID,
        loser_id: UUID,
        session: AsyncSession,
        *,
        reason: FactDeactivationReason = "superseded",
        close: bool = True,
        corrected: bool = False,
    ) -> bool:
        """064 R2: shared supersession primitive extracted from sleep _apply_supersede.

        ``close=False`` never stamps the loser's end. ``corrected=True`` is the explicit mark of a validated
        CORRECTION (only ``_apply_correction``, after ``_correction_ok``, which also passes ``close=False``): it
        alone lets ``may_displace`` replace a dated row it would otherwise keep. With the move rules on, a one-day
        event never supersedes a span: a visit does not end a residence (refused, as by the clobber guard), and a
        dated loser goes only as ``may_displace`` allows.

        Sets ``loser.superseded_by = winner_id``, ``loser.active = False``
        (recording ``reason`` on the row), and writes the ``supersedes`` graph
        edge — all within the caller-owned session.  Caller is responsible for
        ``session.commit()``.

        Returns ``True`` if the supersession was applied, ``False`` if skipped
        due to the clobber guard (loser not found, or already superseded by a
        prior path so the chain would be overwritten) or because the winner
        is gone, inactive or itself superseded (the chain would point at a
        fact nobody can read).

        Both IDs must belong to ``self.agent_id``; cross-agent IDs are not
        validated by this primitive and will return ``False`` silently if the
        loser row is not found.  Callers may ``commit()`` unconditionally even
        when this returns ``False`` — the no-op path writes nothing."""
        await self._lock_agent(session)  # exact-day dates: the agent's writers one at a time
        loser = await self._get_fact_orm(loser_id, session)
        if loser is None:
            return False
        if loser.superseded_by is not None:
            logger.debug(
                "apply_supersession: skip %s — already superseded by %s",
                loser_id,
                loser.superseded_by,
            )
            return False
        winner = await self._get_fact_orm(winner_id, session)
        # active IS NULL counts as active (server default), as in resolve_key_conflict_pair.
        if winner is None or winner.active is False or winner.superseded_by is not None:
            logger.debug("apply_supersession: skip %s — winner %s is not current", loser_id, winner_id)
            return False
        if self._exact_days_on() and is_span(loser) and winner.valid_from is not None and not is_span(winner):
            logger.info("apply_supersession: skip %s — the one-day event %s does not end it", loser_id, winner_id)
            return False
        if not self.may_displace(loser, winner, corrected=corrected):
            logger.info("apply_supersession: skip %s — %s does not displace a dated row", loser_id, winner_id)
            return False
        # S (forward update): the winner started later, so the loser's open
        # interval ends the day before. Only a strictly later known start
        # stamps: a tie or an unknown start never does.
        if (
            close
            and self._temporal_supersession_on()
            and loser.valid_to is None
            and loser.valid_from is not None
            and winner.valid_from is not None
            and winner.valid_from > loser.valid_from
        ):
            loser.valid_to = close_before(winner.valid_from)
        loser.superseded_by = winner_id
        mark_fact_inactive(loser, reason)
        await self._create_graph_edge(winner_id, loser_id, "fact", "fact", "supersedes", 1.0, session)
        return True

    def invalidate_entity_vocab(self) -> None:
        """codex P2 round 13: clear the cached entity-key vocabulary and bump
        its generation counter. Call this AFTER committing entity-key writes
        made outside learn()'s own session — e.g. inherit_conflict_slot_keys
        at a caller-owned commit point (supersede, sleep_handler's F031/F027
        merge sites) — since learn()'s own finally block only invalidates
        for writes made inside ITS OWN commit. Without a post-commit call
        here, a concurrent recall that rebuilds entity_key_vocabulary()
        before the caller's commit lands can re-cache a stale vocab with
        nothing left to invalidate it for the rest of the TTL (same race
        class as rounds 2/3/5, fixed there for learn() specifically)."""
        self._entity_vocab_cache = None
        self._entity_vocab_gen += 1

    def _invalidate_exemplar_cache(self) -> None:
        """F086: clear the cached has_exemplars() probe and bump its
        generation counter. Mirrors invalidate_entity_vocab (see that
        docstring for the race this closes)."""
        self._exemplar_exists_cache = None
        self._exemplar_exists_gen += 1

    async def inherit_conflict_slot_keys(
        self,
        replacement_id: UUID,
        source_ids: list[UUID],
        session: AsyncSession,
        *,
        inherit_temporal: bool = False,
    ) -> None:
        """codex P2 round 9: merged/replacement facts (F031 contradiction-
        resolution MERGE, F027 cluster-consolidation MERGE in sleep_handler.py)
        are created via a bare FactInput carrying only
        subject/content/source/confidence/category — subject_key,
        attribute_key, and entity_keys never carry over from the facts being
        merged, so the replacement silently drops out of R2 same-key
        supersession AND the keyed retrieval leg despite occupying the exact
        same conflict slot the sources did. Call this AFTER the replacement
        fact row exists (its id is known), passing the ids of the facts
        being merged away.

        (a) subject_key/attribute_key are copied from the NEWEST source that
        has BOTH set (as a pair — a half-keyed row is worse than an unkeyed
        one; "newest" matches R2's general most-recent-wins resolution
        spirit when sources disagree).
        (b) entity_keys rows are the DISTINCT UNION of every source's
        fact_entity_keys, inserted for the replacement (ON CONFLICT DO
        NOTHING), capped at entity_keys_max_per_fact — nothing else about
        the source rows is preserved. Postgres-only (on_conflict_do_nothing
        is a Postgres construct), mirroring _confirm_duplicate's dialect
        guard. codex P2 round 10: the copied subject_key is inserted FIRST
        (when present and it passes the entity stop-policy), before the
        capped union query — an unordered ``distinct().limit(max_keys)``
        can return any subset when sources have more than max_keys distinct
        rows, and without reserving a slot for it the subject key set in
        (a) could silently be absent from the replacement's own
        fact_entity_keys rows. The union fill then excludes the subject key
        (already handled) and orders by entity_key for a stable, rerun-safe
        outcome.
        (c) entity_keys_extracted_at is deliberately left untouched (stays
        NULL on the fresh replacement row — the merge FactInput never sets
        entity_keys/entity_extraction_complete, so _learn's stamp never
        fires): the merged CONTENT is new text — an LLM-authored synthesis,
        not any one source's original wording — so the backfill's
        value-side extraction should re-derive entities for it rather than
        inheriting a stale completion signal from facts whose exact content
        no longer exists anywhere.

        codex P2 round 11: this is now also called from the generic
        supersede path (_supersede), whose caller — unlike the two merge
        sites, which always pass a bare subject/content-only FactInput —
        can pass a FactInput that already carries its own subject_key (a
        keyed replacement should win over an inherited one). So the
        subject_key/attribute_key copy in (a), and the subject-key
        reservation in (b), are skipped when the replacement already has a
        subject_key that DIFFERS from what these same sources would copy —
        that's a caller-owned key, not one this helper produced. When the
        existing key instead MATCHES what these sources would produce, the
        copy is treated as a no-op re-application rather than a foreign
        key: this keeps a second, idempotent invocation on an
        already-processed replacement (e.g. a retried merge/backfill call)
        stable, per round 10's rerun-stability contract — round 10's
        distinct().limit(max_keys) cap still needs the subject key
        reserved on every call, not just the first, or a rerun can admit
        one extra union row once the column is no longer NULL. The
        entity-key union insert in (b) stays unconditional and additive
        regardless (ON CONFLICT DO NOTHING makes it safe either way).

        codex P2 round 12: round 11's guard only compared subject_key,
        so a replacement with the SAME subject_key as these sources but a
        DIFFERENT, caller-supplied attribute_key still got that
        attribute_key silently clobbered by the pair-copy — a half-foreign
        pair is exactly the "worse than unkeyed" outcome (a) already warns
        about, just introduced by this guard instead of avoided by it. Both
        slots are now compared, and EITHER one differing from what these
        sources would produce blocks the WHOLE pair-copy (never copy just
        one slot) — the same equality-vs-bare-not-null distinction from
        round 11 is preserved for both slots, so round 10's rerun-stability
        contract still holds (on a rerun both slots already equal what the
        same sources would produce, so the copy is still treated as a
        no-op re-application, not a foreign pair).

        codex P2 round 13: two independent fixes. (1) The entity-key cap
        now counts the replacement's EXISTING rows before spending the
        remaining budget — a fresh max_keys allowance every call, ignoring
        rows the replacement already owns (a keyed FactInput's own
        entity_keys through supersede, or a merge-learn call that confirmed
        an existing fact), could push the total past 2x the configured cap.
        The subject-key reservation is best-effort within this remaining
        budget: it still claims a slot FIRST (displacing potential union
        "filler" keys, not the other way around), but if the replacement
        already has no budget left when this call starts, the subject key
        is simply not inserted this call — nothing is evicted to make room
        for it. (2) This helper's own in-txn cache invalidation (below)
        only protects a reader whose round-trip races the STILL-OPEN
        transaction; it does nothing once the caller's own commit lands,
        because that commit happens in code this helper doesn't control.
        Every caller must now also call the new `invalidate_entity_vocab()`
        AFTER its own commit — done at all three call seams (supersede,
        sleep_handler's F031/F027 merge sites) — mirroring the post-commit
        invalidation `learn()` already does for its own writes (rounds
        2/3/5).

        codex P2 round 15: round 13's cap fix counted only HOW MANY rows
        the replacement already owned, not WHICH ones — a candidate
        (subject key or union key) already present on the replacement
        still spent a slot of the remaining budget even though its insert
        was an ON CONFLICT DO NOTHING no-op (no row actually added). Under
        a tight cap this could silently crowd out a genuinely new source
        key. Now the replacement's existing keys are loaded as a SET, and
        every candidate is checked for membership in it BEFORE either the
        subject-key reservation or the union query spends any budget —
        an already-present candidate costs nothing, so the remaining slots
        go only to insertions that actually happen.

        097: ``inherit_temporal=True`` (the two sleep merge sites only) also
        gives the merged fact its sources' time; see _inherit_temporal_fields.
        The supersede path leaves it False: a superseding fact is a new state,
        and the loser's dates would be wrong on it.

        No commit here — caller-owned session/transaction, same contract as
        apply_supersession above.
        """
        if not source_ids:
            return
        if inherit_temporal:
            await self._inherit_temporal_fields(replacement_id, source_ids, session)

        replacement_row = (
            await session.execute(select(Fact.subject_key, Fact.attribute_key).where(Fact.id == replacement_id))
        ).first()
        replacement_subject_key = replacement_row.subject_key if replacement_row else None
        replacement_attribute_key = replacement_row.attribute_key if replacement_row else None

        sources = (
            await session.execute(
                select(Fact.subject_key, Fact.attribute_key, Fact.learned_at).where(Fact.id.in_(source_ids))
            )
        ).all()
        complete = [s for s in sources if s.subject_key is not None and s.attribute_key is not None]
        newest = max(complete, key=lambda s: s.learned_at) if complete else None
        skip_slot_copy = newest is not None and (
            (replacement_subject_key is not None and replacement_subject_key != newest.subject_key)
            or (replacement_attribute_key is not None and replacement_attribute_key != newest.attribute_key)
        )
        if newest is not None and not skip_slot_copy:
            await session.execute(
                update(Fact)
                .where(Fact.id == replacement_id)
                .values(subject_key=newest.subject_key, attribute_key=newest.attribute_key)
            )

        if session.bind is not None and session.bind.dialect.name == "postgresql":
            max_keys = self._settings.entity_keys_max_per_fact if self._settings else 8
            min_chars = self._settings.entity_key_min_chars if self._settings else 3
            inserted_any = False

            # codex P2 round 13: the replacement may already own entity-key
            # rows (a keyed FactInput through supersede, or a merge-learn
            # call that confirmed an existing fact) — a fresh max_keys
            # budget on every call, on top of rows already there, could
            # push the total to 2x the configured cap. codex P2 round 15:
            # fetch the actual SET of existing keys (not just a count) —
            # round 13's count-only version still spent budget on a
            # candidate that was ALREADY in that set (an ON CONFLICT DO
            # NOTHING no-op adds no row), which could crowd out a
            # genuinely new source key under a tight cap. Every candidate
            # below is checked against this set before an insert is even
            # attempted — deterministic, no rowcount inspection needed.
            existing_keys = set(
                (await session.execute(select(FactEntityKey.entity_key).where(FactEntityKey.fact_id == replacement_id)))
                .scalars()
                .all()
            )
            remaining = max(0, max_keys - len(existing_keys))

            # Reserve a slot for the copied subject_key FIRST, before the
            # capped union query below can crowd it out. Skipped when the
            # pair-copy above was skipped (a foreign, caller-owned slot is
            # present in either subject_key or attribute_key), when no
            # budget remains, or when the subject key is ALREADY among the
            # replacement's existing rows (nothing to insert, no budget
            # spent) — subject-key reservation is best-effort within the
            # cap: a replacement already at/over the cap does not evict an
            # existing row to make room.
            subject_key_value = newest.subject_key if newest is not None and not skip_slot_copy else None
            if (
                subject_key_value
                and is_keyable_entity(subject_key_value, min_chars=min_chars)
                and subject_key_value not in existing_keys
                and remaining > 0
            ):
                await session.execute(
                    pg_insert(FactEntityKey)
                    .values(fact_id=replacement_id, entity_key=subject_key_value, agent_id=self.agent_id)
                    .on_conflict_do_nothing()
                )
                inserted_any = True
                remaining -= 1

            if remaining > 0:
                union_stmt = select(FactEntityKey.entity_key).where(FactEntityKey.fact_id.in_(source_ids))
                # codex P2 round 15: exclude keys already on the replacement
                # (existing rows, plus the subject key handled above) from
                # the candidates BEFORE the LIMIT — so remaining counts only
                # genuinely new rows, never a candidate that would no-op.
                excluded = existing_keys | ({subject_key_value} if subject_key_value else set())
                if excluded:
                    union_stmt = union_stmt.where(FactEntityKey.entity_key.notin_(excluded))
                union_keys = (
                    (await session.execute(union_stmt.distinct().order_by(FactEntityKey.entity_key).limit(remaining)))
                    .scalars()
                    .all()
                )
                for key in union_keys:
                    await session.execute(
                        pg_insert(FactEntityKey)
                        .values(fact_id=replacement_id, entity_key=key, agent_id=self.agent_id)
                        .on_conflict_do_nothing()
                    )
                inserted_any = inserted_any or bool(union_keys)

            if inserted_any:
                self.invalidate_entity_vocab()

    async def _inherit_temporal_fields(
        self,
        replacement_id: UUID,
        source_ids: list[UUID],
        session: AsyncSession,
    ) -> None:
        """097: give a merged fact the time of the facts it replaces.

        Fill-if-empty: a replacement that already has a time keeps it. Statement
        time is the latest of the sources' ``COALESCE(mentioned_at, learned_at)``.
        Event time only under W (``temporal_intervals_enabled``), because with W
        off merged facts stay undated as before:

        - ``valid_from`` is the earliest, and only when every source has one;
          ``valid_to`` is NULL if any source is open, else the latest.
        - An inherited interval also stamps ``event_date_classified_at``, so the
          F075.1 backfill never re-classifies the merged text over it.
        - ``event_date`` is the one date every dated source shares. With no
          interval it becomes a one-day interval. When the interval is wider
          than that day, event_date is dropped: a row's event_date is always
          its whole interval.
        """
        row = (
            await session.execute(
                select(Fact.event_date, Fact.valid_from, Fact.mentioned_at).where(Fact.id == replacement_id)
            )
        ).first()
        sources = (
            await session.execute(
                select(Fact.event_date, Fact.valid_from, Fact.valid_to, Fact.mentioned_at, Fact.learned_at).where(
                    Fact.id.in_(source_ids)
                )
            )
        ).all()
        if row is None or not sources:
            return
        if not self.same_interval(sources):
            # Exact-day dates: an envelope over different intervals erases their boundaries. The callers
            # check same_interval first; raising here rolls the merge's transaction back.
            raise ValueError(f"merge of {len(sources)} facts with different intervals refused (exact-day dates)")
        values: dict[str, Any] = {}
        if row.mentioned_at is None:
            values["mentioned_at"] = latest_statement_time(s.mentioned_at or s.learned_at for s in sources)
        w_on = getattr(self._settings, "temporal_intervals_enabled", False) is True
        if w_on and row.event_date is None and row.valid_from is None:
            valid_from = valid_to = None
            if all(s.valid_from is not None for s in sources):
                valid_from = min(s.valid_from for s in sources)
                if all(s.valid_to is not None for s in sources):
                    valid_to = max(s.valid_to for s in sources)
            dates = {s.event_date for s in sources if s.event_date is not None}
            event_date = dates.pop() if len(dates) == 1 else None
            if event_date is not None:
                if valid_from is None:
                    valid_from = valid_to = event_date
                elif (valid_from, valid_to) != (event_date, event_date):
                    event_date = None
            if valid_from is not None:
                # Stamped as classified, or the F075.1 backfill would re-ask the
                # LLM about the merged text and overwrite the inherited span.
                values.update(
                    valid_from=valid_from,
                    valid_to=valid_to,
                    event_date=event_date,
                    event_date_classified_at=datetime.now(UTC),
                )
        if values:
            await session.execute(update(Fact).where(Fact.id == replacement_id).values(**values))

    # ------------------------------------------------------------------
    # 064 R2: key-conflict resolution
    # ------------------------------------------------------------------

    async def find_key_conflict_pairs(
        self,
        limit: int = 25,
        session: AsyncSession | None = None,
        after: tuple | None = None,
    ) -> list[dict]:
        """064 R2 sleep sweep: active fact pairs sharing (subject_key,
        attribute_key) — the cross-episode conflicts write-time detection
        missed (it only sees pairs at insert). Oldest-first for determinism;
        resolution deactivates losers so re-runs converge.

        The JOIN uses row comparison ``(f1.learned_at, f1.id) <
        (f2.learned_at, f2.id)`` rather than a scalar ``<`` so that pairs
        whose ``learned_at`` values are identical (e.g. two facts committed
        in the same transaction) are still included, with ``id`` as the
        deterministic tiebreak.

        Flag S (bound as ``:temporal``, so the SQL text never changes) also
        leaves out pairs whose intervals share no day: they coexist, and a late
        arrival closed by ``resolve_key_conflict_pair`` becomes such a pair, so
        the sweep converges instead of re-judging it every cycle.

        Exact-day dates (only then is the text changed) keep a one-day event beside a span, in either order, for
        ``resolve_key_conflict_pair``'s point-correction check (``_corrects_a_point``), as on the write path. The
        page stays in database order; the resolver orients such a pair by statement order.

        Args:
            after: Optional paging cursor ``(ts1, id1, ts2, id2)`` — the
                   full 4-tuple of the last pair processed.  The 4-tuple
                   order (f1.learned_at, f1.id, f2.learned_at, f2.id) makes
                   every pair uniquely addressable, so a single f1 with
                   multiple same-key f2 partners no longer causes starvation
                   when all first-page pairs are KEEP_BOTH.  Pass ``None``
                   to start from the oldest pair.

        Returns:
            List of dicts with keys ``id1``, ``id2``, ``c1``, ``c2``,
            ``ts1`` (f1.learned_at), ``ts2`` (f2.learned_at).
        """
        point = (  # exactly one of the two is a one-day event, in either database order
            "\n                           AND (f1.valid_to IS NOT DISTINCT FROM f1.valid_from)"
            "\n                               = (f2.valid_to IS NOT DISTINCT FROM f2.valid_from)"
            if self._exact_days_on()
            else ""
        )
        if after is not None:
            sql = text(f"""
                SELECT f1.id AS id1, f2.id AS id2,
                       f1.content AS c1, f2.content AS c2,
                       f1.learned_at AS ts1, f2.learned_at AS ts2
                FROM heart.facts f1
                JOIN heart.facts f2
                  ON f2.agent_id = f1.agent_id
                 AND f2.subject_key = f1.subject_key
                 AND f2.attribute_key = f1.attribute_key
                 AND (f1.learned_at, f1.id) < (f2.learned_at, f2.id)
                WHERE f1.agent_id = :agent_id
                  AND f1.active = true AND f2.active = true
                  AND f1.source IS DISTINCT FROM 'outside_report'
                  AND f2.source IS DISTINCT FROM 'outside_report'
                  AND f1.subject_key IS NOT NULL AND f1.attribute_key IS NOT NULL
                  AND (f1.event_date IS NULL OR f2.event_date IS NULL
                       OR f1.event_date = f2.event_date)
                  AND NOT (CAST(:temporal AS boolean)
                           AND f1.valid_from IS NOT NULL AND f2.valid_from IS NOT NULL
                           AND (COALESCE(f1.valid_to, DATE 'infinity') < f2.valid_from
                                OR COALESCE(f2.valid_to, DATE 'infinity') < f1.valid_from){point})
                  AND (f1.learned_at, f1.id, f2.learned_at, f2.id)
                      > (:after_ts1, :after_id1, :after_ts2, :after_id2)
                ORDER BY f1.learned_at ASC, f1.id ASC,
                         f2.learned_at ASC, f2.id ASC
                LIMIT :limit
            """)
            params: dict = {
                "agent_id": self.agent_id,
                "limit": limit,
                "after_ts1": after[0],
                "after_id1": after[1],
                "after_ts2": after[2],
                "after_id2": after[3],
                "temporal": self._temporal_supersession_on(),
            }
        else:
            sql = text(f"""
                SELECT f1.id AS id1, f2.id AS id2,
                       f1.content AS c1, f2.content AS c2,
                       f1.learned_at AS ts1, f2.learned_at AS ts2
                FROM heart.facts f1
                JOIN heart.facts f2
                  ON f2.agent_id = f1.agent_id
                 AND f2.subject_key = f1.subject_key
                 AND f2.attribute_key = f1.attribute_key
                 AND (f1.learned_at, f1.id) < (f2.learned_at, f2.id)
                WHERE f1.agent_id = :agent_id
                  AND f1.active = true AND f2.active = true
                  AND f1.source IS DISTINCT FROM 'outside_report'
                  AND f2.source IS DISTINCT FROM 'outside_report'
                  AND f1.subject_key IS NOT NULL AND f1.attribute_key IS NOT NULL
                  AND (f1.event_date IS NULL OR f2.event_date IS NULL
                       OR f1.event_date = f2.event_date)
                  AND NOT (CAST(:temporal AS boolean)
                           AND f1.valid_from IS NOT NULL AND f2.valid_from IS NOT NULL
                           AND (COALESCE(f1.valid_to, DATE 'infinity') < f2.valid_from
                                OR COALESCE(f2.valid_to, DATE 'infinity') < f1.valid_from){point})
                ORDER BY f1.learned_at ASC, f1.id ASC,
                         f2.learned_at ASC, f2.id ASC
                LIMIT :limit
            """)
            params = {"agent_id": self.agent_id, "limit": limit, "temporal": self._temporal_supersession_on()}
        if session is None:
            async with self.db.session() as session:
                rows = await session.execute(sql, params)
                return [dict(r._mapping) for r in rows.fetchall()]
        rows = await session.execute(sql, params)
        return [dict(r._mapping) for r in rows.fetchall()]

    async def resolve_key_conflict_pair(self, id1: UUID, id2: UUID, c1: str, c2: str) -> bool:
        """064 R2 sweep/backfill seam: confirm a same-key pair via the F027
        classifier and resolve per policy. fact1 (id1/c1) is the OLDER fact.
        Owns its session + commit. Returns True iff a supersession was written.
        Fail-open (classifier None / low conf / budget spent / guard) => False.

        NOTE (devil-2 #5): the F075 distinct-event-date exclusion for the sweep
        lives in find_key_conflict_pairs' SQL; the write-time twin lives in
        _resolve_key_conflicts' Python. One rule, two encodings — any future
        change (tolerance windows, date ranges) MUST update both. Both compare
        `date` values (FactInput's validator coerces to datetime.date; the ORM
        column is Date) — the implementer must add the type-equality test below.

        Execution order (codex r8): (1) open session + fetch both rows + None
        guard + staleness guard — free, no budget consumed; (2) _key_budget_ok()
        — consuming; (3) classify; (4) adjudicate + apply_supersession + commit.
        Stale/missing pairs therefore never burn a classifier slot.

        Exact-day dates: a judged CONTRADICTION between two starts keeps both, flagged, and so does a refused
        CORRECTION; with S off so does a judged UPDATE between two starts; with S on or off, so does a judged dated
        pair ``may_displace`` refuses, and so does a one-day event beside a span naming its day
        (``_corrects_a_point``) on any verdict but a validated CORRECTION. Such a point/span pair is judged point
        first whichever row the page lists first, and only when ``_pick_contradiction_winner`` says the span was stated
        later; otherwise both stay, unjudged. Each kept pair gets a ``key_sweep_keep_both`` record, checked before
        step (2) for every dated pair, so it is not judged again until its texts, dates, slot, statement order, S or
        the rule change, or the record expires. Errors, malformed replies (``_judged``) and budget deferrals are never
        recorded.
        """
        async with self.db.session() as session:
            await self._lock_agent(session)  # exact-day dates: the agent's writers one at a time
            f_old = await self._get_fact_orm(id1, session)
            f_new = await self._get_fact_orm(id2, session)
            if f_old is None or f_new is None:
                return False
            # Stale-pair guard (codex r4 P1): skip pairs where either row is
            # no longer active or already has a superseded_by set.  A sweep
            # page can contain A/B, A/C, B/C; resolving A/B deactivates B, so
            # the pre-fetched B/C pair must be skipped or C could be
            # superseded to an inactive winner.  active IS NULL is treated as
            # active (server_default=True, ORM may return None before flush).
            old_active = f_old.active if f_old.active is not None else True
            new_active = f_new.active if f_new.active is not None else True
            if not old_active or not new_active or f_old.superseded_by is not None or f_new.superseded_by is not None:
                logger.debug(
                    "resolve_key_conflict_pair: pair no longer current — skipping (%s, %s)",
                    id1,
                    id2,
                )
                return False
            point = self._corrects_a_point(f_old, f_new, f_new.content)  # judged, but only a CORRECTION acts
            if point or self._corrects_a_point(f_new, f_old, f_old.content):
                # A point and a span naming its day, in either database order: judged point first, and only when
                # the span was stated later. With no reliable statement order both stay, unjudged and unrecorded.
                if (c1, c2) != (f_old.content, f_new.content):
                    return False
                if not point:
                    f_old, f_new, c1, c2, id1, id2 = f_new, f_old, c2, c1, id2, id1
                    point = True
                if self._pick_contradiction_winner(f_old, f_new) is not f_new:
                    return False
            # S: a pair that shares no day coexists. The sweep's SQL already
            # leaves such pairs out, but a page goes stale when an earlier pair
            # on it closed one side, so check again before spending a slot.
            time_relation = self._time_relation(f_old, f_new)
            if (time_relation == "coexist" and not point) or self.periods_differ(
                f_old.content, f_new.content, f_old, f_new
            ):
                return False  # exact-day dates: a different period coexists too; returns before the budget
            verdict = self._compare(f_old, f_new, f_old.content, f_new.content)
            if verdict == "independent" and not point:
                return False  # move rules: a visit or a stay beside a state, never judged
            keep_key = None
            if self._exact_days_on() and (period(f_old).valid_from, period(f_new).valid_from) != (None, None):
                # A dated pair may end kept (a move with S off, or a refused displacement). The page's texts must
                # still be the rows' texts, or a verdict on the old text would be recorded under the new one; the
                # pair is read again next cycle.
                if (c1, c2) != (f_old.content, f_new.content):
                    return False
                keep_key = self._keep_both_key(f_old, f_new)
                if await self._keep_both_recorded(keep_key, session):
                    return False  # kept after judgment, unchanged since: not judged again
            # Budget check after staleness guard (codex r8): stale pairs must
            # not consume a classifier slot — dense clusters of already-resolved
            # pairs would otherwise exhaust the hourly cap on no-ops.
            if not self._key_budget_ok():
                return False
            # Two starts: judged in statement order, so a correction stored first is still NEW.
            swapped = verdict == "adjudicate" and self._later_retraction(f_old, f_new)
            pair = (f_new, f_old) if swapped else (f_old, f_new)
            before = self._deferred_key(*pair) if self._exact_days_on() else None  # read before the judgment
            cls = self._judged("keyed_sweep", await self._classify_fact_pair(*((c2, c1) if swapped else (c1, c2))))
            if not cls:
                return False
            relation = cls.get("relation", "")
            try:
                conf = float(cls.get("confidence", 0.0))
            except (TypeError, ValueError):
                # Malformed confidence (e.g. "high") → fail-open: KEEP BOTH.
                conf = 0.0
            keep = {"key": keep_key, "fact1_id": str(id1), "fact2_id": str(id2)}
            if relation == "CORRECTION" and self._exact_days_on():  # validated, else both stay flagged
                replaced = await self._apply_correction(cls, *pair, session, before)
                if keep_key and replaced is False:  # a refused correction is not judged again while unchanged
                    await self._emit_event(session, _KEY_KEEP_EVENT, keep)
                await session.commit()
                action = "superseded" if replaced else "edge_written" if replaced is False else "discarded"
                self._log_verdict("keyed_sweep", cls, action)
                return bool(replaced)
            if point:  # a point beside a state: any other verdict keeps both, and is not judged again unchanged
                await self._emit_event(session, _KEY_KEEP_EVENT, keep)
                await session.commit()
                self._log_verdict("keyed_sweep", cls, "discarded")
                return False
            if relation == "REFINEMENT" and conf >= 0.5 and not self._invalid(conf, relation):
                # Same edge and floor as the scan and band paths; both facts stay.
                await self._create_graph_edge(f_new.id, f_old.id, "fact", "fact", "refines", 0.8, session)
                await session.commit()
                self._log_verdict("keyed_sweep", cls, "edge_written")
                return False
            if relation not in ("UPDATE", "CONTRADICTION") or self._unsure(conf):
                self._log_verdict("keyed_sweep", cls, "discarded")
                return False
            if before is not None and not await self._unchanged(*pair, before, session):
                await session.commit()  # a deferred record, if any; no keep-both: judged again on its new rows
                self._log_verdict("keyed_sweep", cls, "discarded")
                return False
            if verdict == "adjudicate":
                lost = await self._resolve_adjudicated(relation, f_old, f_new, session)
                if keep_key and lost is None and (relation == "CONTRADICTION" or not self._temporal_supersession_on()):
                    # A flagged contradiction (S on or off) or, with S off, a judged move stays open; the record
                    # keeps it out of later sweeps. Under S a move is closed, and the sweep's SQL leaves it out.
                    await self._emit_event(session, _KEY_KEEP_EVENT, keep)
                await session.commit()
                self._log_verdict("keyed_sweep", cls, _adjudicated_action(relation, lost))
                return lost is not None
            if time_relation == "old_later":
                # S: f_new arrived later but started first. It is closed the day
                # before f_old starts, both stay, and the pair now coexists, so
                # later sweeps leave it alone.
                self._close_late_arrival(f_new, f_old)
                await session.commit()
                self._log_verdict("keyed_sweep", cls, "kept_both")
                return False
            if time_relation == "new_later":
                winner, loser = f_new, f_old  # S: the later start is current
            elif relation == "CONTRADICTION":
                # Gate-1 D1: statement order resolves CONTRADICTION, never the
                # classifier's current_fact verdict — see _pick_contradiction_winner.
                winner = self._pick_contradiction_winner(f_old, f_new)
                if winner is None:
                    await self._flag_contradiction_pair(f_old, f_new, session)
                    # store-P1: this method owns its session; Database.session()
                    # does NOT auto-commit, so an uncommitted KEEP-BOTH flag
                    # would be silently rolled back on close.
                    await session.commit()
                    self._log_verdict("keyed_sweep", cls, "edge_written")
                    return False  # KEEP-BOTH + flag
                loser = f_old if winner is f_new else f_new
            else:
                winner, loser = self._pick_winner(f_new, f_old, cls)
            if not self.may_displace(loser, winner):  # a dated row this one does not displace stays
                if relation == "CONTRADICTION":  # flagged; an UPDATE keeps both unflagged
                    await self._flag_contradiction_pair(f_old, f_new, session)
                if keep_key:  # not judged again while unchanged
                    await self._emit_event(session, _KEY_KEEP_EVENT, keep)
                await session.commit()
                self._log_verdict("keyed_sweep", cls, "edge_written" if relation == "CONTRADICTION" else "kept_both")
                return False
            ok = await self.apply_supersession(winner.id, loser.id, session)
            self._log_verdict("keyed_sweep", cls, "superseded" if ok else "kept_both")
            if ok:
                # R2.6 sampled precision audit hook: caller logs the texts.
                logger.info(
                    "R2 resolved: superseded %r ==> %r",
                    loser.content[:200],
                    winner.content[:200],
                )
            await session.commit()
            return ok

    def _keep_both_key(self, old: Fact, new: Fact) -> str:
        """What a kept move's judgment rests on: both rows' texts, dates, slot and statement times (sorted by
        id), which is the older, S, the classifier model and the rule."""
        rows = sorted((old, new), key=lambda f: str(f.id))
        states = [(str(f.id), self._f031_state(f), f.learned_at) for f in rows]
        parts = (_KEY_KEEP_RULE, self._llm_model, self.agent_id, self._temporal_supersession_on(), rows[0] is old)
        return hashlib.sha256(repr((parts, states)).encode()).hexdigest()

    def _later_retraction(self, old: Fact, new: Fact) -> bool:
        """Exact-day dates: ``old``, stored first, retracts a claim and was stated after ``new``
        (``_pick_contradiction_winner``), so the pair is judged with ``old`` as NEW: a correction ingested before the
        claim it corrects. A tie in statement order keeps the ingestion order (and replaces nothing)."""
        return bool(_RETRACTION.search(old.content or "")) and self._pick_contradiction_winner(old, new) is old

    @staticmethod
    def _deferred_key(old: Fact, new: Fact) -> str:
        """What a deferred correction's judgment rests on: both rows' ids, texts, dates, slots, subjects and statement
        order, in judging order. A change to any of them voids the record."""

        def utc(t: datetime | None) -> datetime | None:  # as the database stores it: an offset or naive as UTC
            return t if t is None else t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)

        states = [
            (str(f.id), FactManager._f031_state(f), (f.subject or "").casefold(), utc(f.mentioned_at))
            + (utc(f.learned_at), f.source_episode_id, f.source_ordinal)
            for f in (old, new)
        ]
        return hashlib.sha256(repr((_CORRECTION_DEFER_EVENT, states)).encode()).hexdigest()

    async def _defer_correction(self, old: Fact, new: Fact, session: AsyncSession) -> None:
        """Exact-day dates: record an unjudged pair for ``retry_deferred_corrections`` when its later statement
        retracts something (only such a text passes ``_correction_ok``). Kept in ``nous_system.events``, like the
        keyed sweep's keep-both records."""
        if not self._exact_days_on():
            return
        if self._later_retraction(old, new):
            old, new = new, old
        if not _RETRACTION.search(new.content or ""):
            return
        data = {"key": self._deferred_key(old, new), "old_id": str(old.id), "new_id": str(new.id)}
        await self._emit_event(session, _CORRECTION_DEFER_EVENT, data)

    def _deferred_live(self, key: str, old: Fact | None, new: Fact | None) -> bool:
        """Both rows of a deferred record still this agent's, active and not superseded, under one subject (or
        none), and unchanged since it was recorded (``_deferred_key``)."""
        return (
            old is not None
            and new is not None
            and all(f.active is not False and f.superseded_by is None for f in (old, new))
            and (old.subject or "").casefold() == (new.subject or "").casefold()
            and self._deferred_key(old, new) == key
        )

    async def retry_deferred_corrections(self, limit: int = _CORRECTION_RETRY_MAX) -> int:
        """Exact-day dates, sleep: judge up to ``limit`` recorded corrections (``_defer_correction``), one per key,
        the least recently tried first, then the oldest, while the key budget lasts; a record voided unjudged spends
        none of the limit. Each pair is read first (``_deferred_live``); a record that no longer holds is voided.
        After the judgment both rows are locked in id order and read fresh, and a record done meanwhile is skipped,
        one changed meanwhile voided: no lock is held over the model call, and competing retries apply a record
        once. Only a validated CORRECTION acts (``_apply_correction``, which flags a refused one); any other verdict
        is discarded. A judged or voided record is marked done; a missing or malformed reply, or an error, marks it
        tried and leaves it for a later sleep, as a spent budget leaves every record after it. A start correction
        (kind "start", ``_correct_start``) is read through its lookup (``_start_evidence``) before the judgment and
        again under the lock, judged on the replacement row and the user's turn and applied by
        ``_apply_start_correction``. A blocked late join (kind "join") runs ``_join_late_point`` again, unjudged, and
        stays tried while its row is live and not joined. Returns the number replaced."""
        if not self._exact_days_on() or self._llm is None:
            return 0
        # NOT IN and a join over uncorrelated sets: a correlated subquery on data->>'key' took a nested loop under
        # asyncpg's generic plan (see the F031 period skips).
        sql = text("""
            WITH pending AS (
                SELECT d.data->>'key' AS key, min(d.data->>'old_id') AS old_id, min(d.data->>'new_id') AS new_id,
                       min(d.data->>'kind') AS kind, min(d.id::text) AS event_id, min(d.created_at) AS first_at
                FROM nous_system.events d
                WHERE d.agent_id = :agent_id AND d.event_type = :deferred
                  AND d.created_at > now() - (:days * interval '1 day')
                  AND d.data->>'key' IS NOT NULL
                GROUP BY d.data->>'key'
            ), tried AS (
                SELECT t.data->>'key' AS key, max(t.created_at) AS last_at
                FROM nous_system.events t
                WHERE t.agent_id = :agent_id AND t.event_type = :tried
                  AND t.created_at > now() - (:days * interval '1 day')
                GROUP BY t.data->>'key'
            )
            SELECT p.key, p.old_id, p.new_id, p.kind, p.event_id
            FROM pending p LEFT JOIN tried t ON t.key = p.key
            WHERE p.key NOT IN (
                SELECT e.data->>'key' FROM nous_system.events e
                WHERE e.agent_id = :agent_id AND e.event_type = :done AND e.data->>'key' IS NOT NULL
            )
            ORDER BY t.last_at NULLS FIRST, p.first_at, p.key
            LIMIT :rows
        """)
        params = {
            "agent_id": self.agent_id,
            "deferred": _CORRECTION_DEFER_EVENT,
            "done": _CORRECTION_DONE_EVENT,
            "tried": _CORRECTION_TRIED_EVENT,
            "days": _CORRECTION_DEFER_DAYS,
            "rows": limit * 5,  # voided records cost no call: read past them, up to ``limit`` judgments
        }
        async with self.db.session() as session:
            records = (await session.execute(sql, params)).all()
        replaced = calls = 0
        for rec in records:
            if calls >= limit:
                break
            try:
                ids = (UUID(rec.old_id), UUID(rec.new_id))
                if rec.kind == "join":  # a blocked late join (``_join_late_point``): no judgment, run again
                    async with self.db.session() as session:
                        late = await self._get_fact_orm(ids[1], session)
                        joined = late is not None and await self._join_late_point(late, session, retry=True) is not None
                        live = late is not None and late.active is not False and late.superseded_by is None
                        done = _CORRECTION_TRIED_EVENT if live and not joined else _CORRECTION_DONE_EVENT
                        await self._emit_event(session, done, {"key": rec.key})
                        await session.commit()
                    replaced += joined
                    continue
                start = rec.kind == "start"  # a start correction (``_correct_start``): judged on the user's turn
                async with self.db.session() as session:  # closed before the model call: no transaction held over it
                    old, new = [await self._get_fact_orm(i, session) for i in ids]
                    if start:  # the lookup again, on the rows as they are now
                        said = await self._start_evidence(rec.key, old, new, session)
                        texts = (old.content, self._start_judged(new, said)) if said else None
                    else:
                        texts = (old.content, new.content) if self._deferred_live(rec.key, old, new) else None
                cls = vector = None
                if texts:
                    if not self._key_budget_ok():
                        break
                    calls += 1
                    cls = self._judged("deferred", await self._classify_fact_pair(*texts))
                if cls is not None and start and self._successor_text(old, new):  # Q1(b): embedded before any lock
                    cls = cls if (vector := await self._successor_vector(old, new)) is not None else None
                async with self.db.session() as session:
                    if texts and cls is None:  # no judgment: tried again after the records not tried since
                        await self._emit_event(session, _CORRECTION_TRIED_EVENT, {"key": rec.key})
                        await session.commit()
                        continue
                    await self._lock_days(session, old, new)  # their start days, as read before the judgment
                    # A start correction's duplicate move point (``_start_group``) is locked with its rows.
                    points = await self._start_group(old, new, session) if start and old and new else None
                    rows = await self._lock_pair(session, *ids, *[p.id for p in points or []])
                    old, new = rows.get(ids[0]), rows.get(ids[1])
                    done = await session.scalar(
                        select(Event.id)
                        .where(
                            Event.agent_id == self.agent_id,
                            Event.event_type == _CORRECTION_DONE_EVENT,
                            Event.data["key"].astext == rec.key,
                        )
                        .limit(1)
                    )
                    if done is not None:
                        continue  # a competing retry applied or voided it while this one judged
                    ok = False
                    # Under the lock the start lookup runs again: the same rows on the same turn, still in order.
                    if cls is not None and start and (said := await self._start_evidence(rec.key, old, new, session)):
                        action = await self._apply_start_correction(cls, old, new, said, session, vector)
                        ok = action == "superseded"
                        self._log_verdict("deferred", cls, action)
                    elif cls is not None and not start and self._deferred_live(rec.key, old, new):
                        corrects = cls.get("relation") == "CORRECTION"
                        ok = corrects and await self._apply_correction(cls, old, new, session)
                        action = "superseded" if ok else "edge_written" if corrects else "discarded"
                        self._log_verdict("deferred", cls, action)
                    elif cls is not None:
                        self._log_verdict("deferred", cls, "discarded")  # a row changed during the judgment
                    await self._emit_event(session, _CORRECTION_DONE_EVENT, {"key": rec.key})
                    await session.commit()
                replaced += ok
            except Exception:  # its transaction rolled back; one failing record must not stop every later sleep
                logger.warning("Deferred correction %s failed: tried again after the rest", rec.event_id, exc_info=True)
                async with self.db.session() as session:
                    await self._emit_event(session, _CORRECTION_TRIED_EVENT, {"key": rec.key})
                    await session.commit()
        return replaced

    async def _keep_both_recorded(self, key: str, session: AsyncSession) -> bool:
        """A ``key_sweep_keep_both`` record for ``key`` within ``_KEY_KEEP_DAYS``."""
        sql = text("""
            SELECT 1 FROM nous_system.events
            WHERE agent_id = :agent_id AND event_type = :event_type
              AND created_at > now() - (:days * interval '1 day')
              AND data->>'key' = :key
            LIMIT 1
        """)
        params = {"agent_id": self.agent_id, "event_type": _KEY_KEEP_EVENT, "days": _KEY_KEEP_DAYS, "key": key}
        return (await session.execute(sql, params)).first() is not None

    async def _resolve_key_conflicts(
        self,
        fact: Fact,
        input: FactInput,
        session: AsyncSession,
        exclude_ids: list[UUID],
        keep_both_ids: list[UUID] | None = None,
        resolved: set[UUID] | None = None,
    ) -> bool:
        """064 R2.1/R2.2: same-(subject_key, attribute_key) conflict resolution.

        Precedence (binding, reviews RC-4/AC-3):
          1. F075 — differing non-null event_dates => distinct events, KEEP BOTH.
          2. Classifier confirm — only UPDATE/CONTRADICTION at conf >= 0.8
             counts as a same-slot conflict; anything else KEEPS BOTH.
          3. Policy picks the winner: ordinal (same-episode, both ordinals
             present) else recency (learned_at).
        Never deletes; loser keeps full lineage via apply_supersession.

        Flag S replaces 1 with "intervals that share no day coexist" and, after
        2, lets the intervals decide direction: the later start wins, and a new
        fact that started earlier is closed the day before ``old`` starts, with
        both kept. Undated pairs keep 3, with statement time before learned_at.

        Returns True when the newly-inserted fact (``fact``) lost and is now
        inactive; False otherwise (codex r11).

        Codex r11 FIX 1: when ``keep_both_ids`` is provided, the id of any
        fact flagged KEEP-BOTH via ``_flag_contradiction_pair`` is appended
        to it, so ``_learn`` can exclude it from a subsequent contradiction
        scan in the same learn.
        """
        cap = self._settings.supersession_key_candidates_cap if self._settings else 8
        rows = await session.execute(
            select(Fact)
            .where(
                Fact.agent_id == self.agent_id,
                Fact.active == True,  # noqa: E712
                Fact.subject_key == input.subject_key,
                Fact.attribute_key == input.attribute_key,
                Fact.id != fact.id,
            )
            .order_by(Fact.learned_at.desc())
            .limit(cap)
        )
        for old in rows.scalars().all():
            if old.id in exclude_ids:
                continue
            # S: ``fact`` carries its interval, closed below if it arrives late.
            time_relation = self._time_relation(old, fact)
            if time_relation == "coexist" and not self._corrects_a_point(old, fact, fact.content):
                continue  # S: intervals that share no day, never supersede (a point the new text corrects is judged)
            if self.periods_differ(old.content, fact.content, old, fact):
                continue  # exact-day dates: a different event period, never supersede
            verdict = self._compare(old, fact, old.content, fact.content)
            if verdict == "independent" and not self._corrects_a_point(old, fact, fact.content):
                continue  # move rules: a visit or a stay beside a state, never judged against it
            if input.event_date is not None and old.event_date is not None and input.event_date != old.event_date:
                continue  # F075 precedence: distinct events, never supersede
            if resolved is not None:
                resolved.add(old.id)
            if not self._key_budget_ok():
                logger.warning("R2: key-conflict classifier hourly budget spent — deferring to sleep sweep")
                return False
            # Two starts: judged in statement order, so a correction stored first is still NEW.
            swapped = verdict == "adjudicate" and self._later_retraction(old, fact)
            texts = (input.content, old.content) if swapped else (old.content, input.content)
            pair = (fact, old) if swapped else (old, fact)
            before = self._deferred_key(*pair) if self._exact_days_on() else None  # read before the judgment
            cls = self._judged("keyed_write", await self._classify_fact_pair(*texts))
            if not cls:
                continue  # fail-open: KEEP BOTH
            relation = cls.get("relation", "")
            try:
                conf = float(cls.get("confidence", 0.0))
            except (TypeError, ValueError):
                # Malformed confidence (e.g. "high") → fail-open: KEEP BOTH.
                conf = 0.0
            if relation == "CORRECTION" and self._exact_days_on():
                replaced = await self._apply_correction(cls, *pair, session, before)
                if replaced is False and keep_both_ids is not None:
                    keep_both_ids.append(old.id)
                action = "superseded" if replaced else "edge_written" if replaced is False else "discarded"
                self._log_verdict("keyed_write", cls, action)
                if replaced and swapped:
                    return True  # the new row was the claim the stored correction retracts
                continue
            if (
                relation == "REFINEMENT"
                and conf >= 0.5
                and verdict != "independent"
                and not self._invalid(conf, relation)
            ):
                # Same edge and floor as the scan and band paths; both facts stay.
                await self._create_graph_edge(fact.id, old.id, "fact", "fact", "refines", 0.8, session)
                self._log_verdict("keyed_write", cls, "edge_written")
                continue
            if verdict == "independent" or relation not in ("UPDATE", "CONTRADICTION") or self._unsure(conf):
                self._log_verdict("keyed_write", cls, "discarded")
                continue  # not a confirmed same-slot conflict; a point beside a span needs a correction
            if before is not None and not await self._unchanged(*pair, before, session):
                self._log_verdict("keyed_write", cls, "discarded")
                continue
            if verdict == "adjudicate":
                lost = await self._resolve_adjudicated(relation, old, fact, session)
                self._log_verdict("keyed_write", cls, _adjudicated_action(relation, lost))
                if lost is fact:
                    return True
                if lost is None and keep_both_ids is not None:
                    keep_both_ids.append(old.id)
                continue
            if time_relation == "old_later":
                # S: the new fact arrived late and started first. It is closed
                # the day before ``old`` starts, and both stay current.
                self._close_late_arrival(fact, old)
                self._log_verdict("keyed_write", cls, "kept_both")
                if keep_both_ids is not None:
                    keep_both_ids.append(old.id)
                continue
            if time_relation == "new_later":
                winner, loser = fact, old  # S: the later start is current
            elif relation == "CONTRADICTION":
                # Gate-1 D1: statement order resolves CONTRADICTION, never the
                # classifier's current_fact verdict (a memory store records
                # what was said; a user's correction must beat the model's
                # prior). See _pick_contradiction_winner.
                winner = self._pick_contradiction_winner(old, fact)
                if winner is None:
                    await self._flag_contradiction_pair(old, fact, session)
                    self._log_verdict("keyed_write", cls, "edge_written")
                    if keep_both_ids is not None:
                        keep_both_ids.append(old.id)
                    continue  # KEEP-BOTH + flag
                loser = old if winner is fact else fact
            else:  # UPDATE — mutable state; ordinal (reading order) is the authority signal
                winner, loser = self._pick_winner(fact, old, cls)
            if not self.may_displace(loser, winner):  # a dated row this one does not displace stays
                if relation == "CONTRADICTION":  # flagged; an UPDATE keeps both unflagged
                    await self._flag_contradiction_pair(old, fact, session)
                self._log_verdict("keyed_write", cls, "edge_written" if relation == "CONTRADICTION" else "kept_both")
                if keep_both_ids is not None:
                    keep_both_ids.append(old.id)
                continue
            ok = await self.apply_supersession(winner.id, loser.id, session)
            self._log_verdict("keyed_write", cls, "superseded" if ok else "kept_both")
            if loser.id == fact.id:
                return True  # codex r11: new fact lost — it is inactive; stop scanning
        return False

    def _pick_winner(self, new_fact: Fact, old_fact: Fact, classification: dict | None = None):
        """R2.2 policy for UPDATE conflicts. Returns (winner, loser).
        Precedence: same-episode positional ordinal (reading order) →
        classifier current_fact → recency (later learned_at). CONTRADICTION
        is resolved by _pick_contradiction_winner — statement order only,
        never this method or the classifier's current_fact verdict."""
        policy = getattr(self._settings, "supersession_policy", "ordinal") if self._settings else "ordinal"
        if (
            policy == "ordinal"
            and new_fact.source_ordinal is not None
            and old_fact.source_ordinal is not None
            and new_fact.source_episode_id is not None
            and new_fact.source_episode_id == old_fact.source_episode_id
        ):
            return (new_fact, old_fact) if new_fact.source_ordinal >= old_fact.source_ordinal else (old_fact, new_fact)
        # No comparable ordinals: respect an explicit classifier direction.
        current = (classification or {}).get("current_fact", "")
        if current == "old":
            return (old_fact, new_fact)
        if current == "new":
            return (new_fact, old_fact)
        # recency fallback (also the 'recency' policy): later learned_at wins;
        # the just-inserted fact's learned_at is now(), so new wins unless the
        # DB clock says otherwise (backfill can set learned_at explicitly).
        if self._temporal_supersession_on():
            # S: statement time first, learned_at on a tie; still a tie: new wins.
            if self._later_statement(old_fact, new_fact) is old_fact:
                return (old_fact, new_fact)
            return (new_fact, old_fact)
        new_ts = new_fact.learned_at
        old_ts = old_fact.learned_at
        if new_ts is not None and old_ts is not None and old_ts > new_ts:
            return (old_fact, new_fact)
        return (new_fact, old_fact)

    @staticmethod
    def _later_statement(a: Fact, b: Fact) -> Fact | None:
        """S: which fact was said later. Statement time is ``mentioned_at``, else
        ``learned_at``. Facts from one episode share its start, so a tie there
        falls to ``learned_at``. None when both tie or a time is missing."""
        for key in (lambda f: f.mentioned_at or f.learned_at, lambda f: f.learned_at):
            ta, tb = key(a), key(b)
            if ta is not None and tb is not None and ta != tb:
                return a if ta > tb else b
        return None

    def _pick_contradiction_winner(self, old_fact: Fact, new_fact: Fact) -> Fact | None:
        """Gate-1 D1: CONTRADICTION resolves by TESTIMONY ORDER, never by which
        claim the model believes is true (a memory store records what was said;
        a user's correction must beat the model's prior). Same-episode ordinal
        -> later learned_at -> None (KEEP-BOTH + flag, the fail-open default).

        Codex r15: EQUAL same-episode ordinals (e.g. a re-extraction or
        backfill run that assigns duplicate positional ordinals) carry no
        order signal — the prior `>=` crowned `new_fact` on a tie, making
        resolution a coin-flip on call/UUID order rather than genuine
        testimony order, exactly the corruption class this fix removes.
        Equality now falls through to the learned_at tiebreak instead of
        being treated as new_fact reading later.

        Flag S puts statement time (``mentioned_at``, else ``learned_at``)
        before ``learned_at``: a backfill or a backdated ingest learns facts in
        another order than they were said."""
        if (
            old_fact.source_ordinal is not None
            and new_fact.source_ordinal is not None
            and old_fact.source_episode_id is not None
            and old_fact.source_episode_id == new_fact.source_episode_id
        ):
            if new_fact.source_ordinal > old_fact.source_ordinal:
                return new_fact
            if old_fact.source_ordinal > new_fact.source_ordinal:
                return old_fact
            # Equal ordinals: no order signal from position — fall through.
        if self._temporal_supersession_on():
            # S: statement time (mentioned_at, else learned_at), then learned_at.
            return self._later_statement(old_fact, new_fact)
        if old_fact.learned_at != new_fact.learned_at:
            return new_fact if new_fact.learned_at > old_fact.learned_at else old_fact
        return None

    async def _flag_contradiction_pair(self, a: Fact, b: Fact, session: AsyncSession) -> None:
        """KEEP-BOTH marking — mirrors _find_contradiction's flag primitives
        (contradiction_of assignment + contradicts edge + the same -0.2
        confidence decrement on the OLDER fact), so all keep-both sites
        behave uniformly (review store-P2 + devil-P3-2: match existing,
        don't innovate). See r13 below: the column assignment is scoped to
        first-flag only, not unconditional.

        Final review C1: a KEEP-BOTH pair never sets superseded_by, so it stays
        active and keeps re-surfacing to this same code path on every later
        sleep sweep / backfill re-run (find_key_conflict_pairs has no
        already-flagged exclusion and the sweep cursor wraps). Without a
        convergence guard, each re-run re-decrements `a.confidence` by another
        -0.2, compounding toward 0. Idempotent: a repeat call for an
        already-flagged pair is a no-op.

        Codex r1: the column-only guard above forgets pairs in a 3+ fact
        cluster — `contradiction_of` is a single-valued column, so flagging
        (B, C) after (A, C) overwrites C's column from A.id to B.id; a later
        re-scan of (A, C) then sees a column mismatch and would re-decrement
        A.confidence. A `contradicts` edge is written for EVERY flagged pair
        and is never overwritten, so it is the authoritative idempotence
        check — query it in EITHER direction. The column check stays as a
        cheap fast path for the common single-pair case; the edge query is
        the correctness backstop for clusters.

        Codex r3: the documented rollback (backfill_supersession.py header)
        deletes `contradicts` edges but leaves `contradiction_of` as accepted
        residue. A prior version of this guard returned early on either check
        passing — which left the graph permanently missing the edge after a
        rollback, since a re-run would hit the (still-set) column fast path
        and exit before ever touching the edge table. The -0.2 decrement is
        the only ONE-TIME effect and stays gated on `already_flagged`
        (column OR edge — either proves a prior pass); edge creation runs
        UNCONDITIONALLY every call — idempotent via on_conflict_do_nothing —
        so a rolled-back edge is recreated on the next pass while confidence
        is never touched twice. (The column assignment was ALSO
        unconditional at this point in the file's history; r13 below moved
        it inside the `not already_flagged` guard — see that note for why.)

        Codex r12: a sweep revisit can present the SAME pair with (a, b)
        roles REVERSED from the original flagging call (equal-learned_at
        pairs are UUID-ordered by find_key_conflict_pairs, which can flip
        which fact lands in id1/id2 across runs). The bidirectional edge
        query correctly recognized this pair as already-flagged for the
        decrement guard — but it was previously only ever run as a
        column-fast-path FALLBACK, so the edge write below stayed
        unconditional and, called with roles reversed, wrote a SECOND
        contradicts edge in the opposite direction. Edge existence is now
        always computed once and used to gate the edge write directly; the
        confidence-decrement guard is unchanged (column match OR edge
        exists, either direction).

        Codex r13: the column write had the SAME reverse-revisit bug as r12's
        edge write, and for a different reason — a reversed-roles revisit
        also sets `b.contradiction_of = a.id` unconditionally, which (with
        a/b swapped) points the OTHER fact back at the first, leaving both
        facts pointing at each other on what should be an idempotent no-op.
        Unlike the edge, the column never needs repair-on-revisit: rollback
        (backfill_supersession.py) deletes `contradicts` edges but leaves
        `contradiction_of` as accepted residue, so it is never cleared and
        never needs recreating. Writing it ONLY on first flag (inside
        `not already_flagged`) makes a reverse revisit a true no-op while
        still preserving r1's cluster semantics: a genuinely NEW pair (no
        column match, no edge) still decrements and the column still
        reflects last-writer-wins across a cluster.

        Codex r14: the composite of r3 + r13 — post-rollback (edge deleted,
        column residue intact) PLUS a sweep revisit in reversed order. The
        one-way `column_match = b.contradiction_of == a.id` only checks
        THIS call's `b` side; the residue from the original flag sits on
        the OTHER side (`a.contradiction_of == b.id` in this call's roles).
        With the edge gone (rollback) and the column check missing the
        reversed residue, `already_flagged` fell through False —
        re-decrementing confidence a second time and writing a fresh
        column + edge in the reverse direction. `column_match` is now
        checked in BOTH directions. Edge repair must still recreate the
        edge in its ORIGINAL recorded orientation (not necessarily this
        call's (b, a)) — whichever fact's column points at the other is
        the historical source; only a genuinely new, never-flagged pair
        (neither column set) defaults to this call's (b, a)."""
        column_match = b.contradiction_of == a.id or a.contradiction_of == b.id
        existing = await session.execute(
            select(GraphEdge.id)
            .where(GraphEdge.agent_id == self.agent_id)
            .where(GraphEdge.relation == "contradicts")
            .where(
                or_(
                    and_(GraphEdge.source_id == b.id, GraphEdge.target_id == a.id),
                    and_(GraphEdge.source_id == a.id, GraphEdge.target_id == b.id),
                )
            )
            .limit(1)
        )
        edge_exists = existing.first() is not None
        already_flagged = column_match or edge_exists
        if not already_flagged:
            # Codex r8: `a.confidence or 1.0` treats a legitimate 0.0 as
            # missing and RAISES it to 0.8 on flagging. `is None` is the
            # correct missing-value check; a fact that is already at 0.0
            # confidence must stay there.
            base = 1.0 if a.confidence is None else a.confidence
            a.confidence = max(0.0, base - 0.2)
            b.contradiction_of = a.id
        if not edge_exists:
            # Codex r14: repair follows the RECORDED direction — whichever
            # fact's column points at the other is the original source,
            # regardless of which role it plays in THIS call. A brand-new
            # pair (neither column set yet) has no recorded direction, so it
            # defaults to this call's (b, a), matching first-flag orientation.
            if a.contradiction_of == b.id:
                await self._create_graph_edge(a.id, b.id, "fact", "fact", "contradicts", 1.0, session)
            else:
                await self._create_graph_edge(b.id, a.id, "fact", "fact", "contradicts", 1.0, session)

    # ------------------------------------------------------------------
    # contradict()
    # ------------------------------------------------------------------

    async def contradict(
        self,
        fact_id: UUID,
        contradicting_fact: FactInput,
        session: AsyncSession | None = None,
    ) -> FactDetail:
        """Store a fact that contradicts an existing one."""
        if session is None:
            async with self.db.session() as session:
                result = await self._contradict(fact_id, contradicting_fact, session)
                await session.commit()
                return result
        return await self._contradict(fact_id, contradicting_fact, session)

    async def _contradict(
        self,
        fact_id: UUID,
        contradicting_fact: FactInput,
        session: AsyncSession,
    ) -> FactDetail:
        await self._lock_agent(session)  # exact-day dates: the agent's writers one at a time
        # Verify target fact exists
        old_fact = await self._get_fact_orm(fact_id, session)
        if old_fact is None:
            raise ValueError(f"Fact {fact_id} not found")
        if self._exact_days_on():
            old_fact = await self._live_target(fact_id, session)

        # F023: Bypass admission gate for intentional contradictions
        bypass_input = contradicting_fact.model_copy(update={"source": "contradict"})
        new_detail = await self._learn(bypass_input, [fact_id], False, session)
        if isinstance(new_detail, FactRejected):
            raise RuntimeError("Contradict bypass failed — admission should not reject bypassed sources")

        # Set contradiction_of on the new fact
        new_fact_orm = await self._get_fact_orm(new_detail.id, session)
        if new_fact_orm is not None:
            new_fact_orm.contradiction_of = fact_id
            await session.flush()

        # F022: Bridge — also create graph edge
        await self._create_graph_edge(new_detail.id, fact_id, "fact", "fact", "contradicts", 1.0, session)

        # Reduce confidence of old fact by 0.2 (min 0.0)
        old_confidence = 1.0 if old_fact.confidence is None else old_fact.confidence
        old_fact.confidence = max(0.0, old_confidence - 0.2)
        await session.flush()

        # Re-read new fact to get updated contradiction_of
        updated = await self._get_fact_orm(new_detail.id, session)
        return self._to_detail(updated)

    # ------------------------------------------------------------------
    # get()
    # ------------------------------------------------------------------

    async def get(self, fact_id: UUID, session: AsyncSession | None = None) -> FactDetail | None:
        """Fetch a single fact."""
        if session is None:
            async with self.db.session() as session:
                return await self._get(fact_id, session)
        return await self._get(fact_id, session)

    async def _get(self, fact_id: UUID, session: AsyncSession) -> FactDetail | None:
        fact = await self._get_fact_orm(fact_id, session)
        if fact is None:
            return None
        return self._to_detail(fact)

    # ------------------------------------------------------------------
    # list_by_category() — Tier 1 always-on facts
    # ------------------------------------------------------------------

    async def list_by_category(
        self,
        categories: list[str],
        active_only: bool = True,
        limit: int = 20,
        session: AsyncSession | None = None,
        exclude_sources: list[str] | None = None,
        require_tag: str | None = None,
        learned_within_days: int | None = None,
    ) -> list[FactSummary]:
        """Load facts by category without semantic search.

        Used for Tier 1 always-on context (preference, person, rule facts).
        ``exclude_sources`` filters at SQL level (so excluded rows never
        consume the LIMIT), NULL-safe: NULL-source legacy facts always kept.
        ``require_tag`` restricts to facts carrying that tag in the ``tags``
        ARRAY (profile core curation); ``learned_within_days`` restricts to
        facts learned within the window (probation). Both default None →
        byte-identical to callers that omit them.
        """
        if session is None:
            async with self.db.session() as session:
                return await self._list_by_category(
                    categories, active_only, limit, session, exclude_sources, require_tag, learned_within_days
                )
        return await self._list_by_category(
            categories, active_only, limit, session, exclude_sources, require_tag, learned_within_days
        )

    async def _list_by_category(
        self,
        categories: list[str],
        active_only: bool,
        limit: int,
        session: AsyncSession,
        exclude_sources: list[str] | None = None,
        require_tag: str | None = None,
        learned_within_days: int | None = None,
    ) -> list[FactSummary]:
        stmt = select(Fact).where(
            Fact.agent_id == self.agent_id,
            Fact.category.in_(categories),
        )
        if active_only:
            stmt = stmt.where(Fact.active == True)  # noqa: E712
        if require_tag is not None:
            # ARRAY membership: `require_tag = ANY(tags)`. NULL-tags rows are
            # correctly excluded (they carry no tag).
            stmt = stmt.where(Fact.tags.any(require_tag))
        if learned_within_days is not None:
            from datetime import datetime, timedelta

            cutoff = datetime.now(UTC) - timedelta(days=learned_within_days)
            stmt = stmt.where(Fact.learned_at >= cutoff)
        if exclude_sources:
            # Category-scoped (codex r1): only RULE facts from excluded sources
            # are filtered — the polluting combination. A genuine sleep-reflected
            # preference/person fact must stay: Tier-1 is its ONLY pre-turn
            # channel (tier-1 categories are excluded from tier-3 search), so a
            # source-only predicate would strand it entirely. NULL-safe: a plain
            # NOT IN silently drops NULL-source rows (legacy facts predate
            # source stamping).
            stmt = stmt.where(
                or_(
                    Fact.source.is_(None),
                    Fact.source.notin_(exclude_sources),
                    Fact.category != "rule",
                )
            )
        # Tie-break equal confidence by recency so a newer correction is never
        # crowded out by an older fact at the same confidence (2026-07-23 plan).
        # Unconditional (no flag): replaces DB-undefined tie order with a
        # deterministic one.
        stmt = stmt.order_by(Fact.confidence.desc(), Fact.learned_at.desc()).limit(limit)
        result = await session.execute(stmt)
        facts = result.scalars().all()
        return [
            FactSummary(
                id=f.id,
                content=f.content,
                category=f.category,
                subject=f.subject,
                confidence=1.0 if f.confidence is None else f.confidence,
                active=f.active if f.active is not None else True,
                score=1.0,  # Tier 1: always-on, no relevance ranking
                actionable=f.actionable,
                actionable_confidence=f.actionable_confidence,
                tags=list(f.tags or []),
                event_date=f.event_date,  # F075
                learned_at=f.learned_at,
                overrides_prior=bool(f.overrides_prior or False),  # R2.4
                source=f.source,  # K-13
                **_temporal_kwargs(f),
            )
            for f in facts
        ]

    # ------------------------------------------------------------------
    # find_similar_for_dedup()
    # ------------------------------------------------------------------

    async def find_similar_for_dedup(
        self,
        content: str,
        limit: int = 5,
        session: AsyncSession | None = None,
        *,
        exclude_sources: Sequence[str] | None = None,
    ) -> list[FactSummary]:
        """Raw-cosine nearest-neighbor probe for write-path dedup (audit S1).

        Unlike :meth:`search`, the ``score`` on each summary is the raw
        cosine similarity in ``[0, 1]`` — a calibrated closeness measure a
        dedup threshold can be meaningfully compared against. RRF scores
        from ``search()`` encode *rank*, not closeness: the nearest fact
        scores ~0.98 at limit=1 no matter how dissimilar it is, which made
        every RRF-thresholded dedup pre-check fire unconditionally.

        Also deliberately does NOT fire access tracking — a dedup probe is
        not a recall, and tracking it inflated ``recall_count`` /
        ``last_recalled_at`` on facts no consumer ever saw (audit S9).

        Codex r11 (F086): ``exclude_sources`` filters those source values out of
        the candidate set so a NON-exemplar Leg-1 dedup candidate is never
        confirm-dropped against a backfilled ``exemplar_extractor`` row (which
        shares near-identical text with conversational utterances but must not
        swallow them). NULL-source rows always stay INCLUDED. Only the Leg-1
        dedup probes pass this; other consumers keep full visibility.

        Returns ``[]`` when the embedding cannot be generated, so dedup
        degrades the same way ``_learn``'s embed-failure path does.
        Results are similarity-descending.
        """
        if session is None:
            async with self.db.session() as session:
                return await self._find_similar_for_dedup(content, limit, session, exclude_sources)
        return await self._find_similar_for_dedup(content, limit, session, exclude_sources)

    async def get_superseded_contents(
        self,
        fact_ids: list[UUID],
        session: AsyncSession | None = None,
    ) -> dict[UUID, list[str]]:
        """Map superseder fact id -> contents of facts it superseded (max 2, newest first).

        Reads the authoritative ``superseded_by`` column (NOT graph edges, which
        historically lag it). Includes inactive rows on purpose — supersession
        deactivates the old fact, and the old content is exactly what the
        lineage annotation needs. Agent-scoped like every FactManager read.
        """
        if not fact_ids:
            return {}
        if session is None:
            async with self.db.session() as session:
                return await self._get_superseded_contents_impl(fact_ids, session)
        return await self._get_superseded_contents_impl(fact_ids, session)

    async def _get_superseded_contents_impl(self, fact_ids: list[UUID], session: AsyncSession) -> dict[UUID, list[str]]:
        stmt = (
            select(Fact.superseded_by, Fact.content)
            .where(
                Fact.agent_id == self.agent_id,
                Fact.superseded_by.in_(fact_ids),
            )
            .order_by(Fact.created_at.desc(), Fact.id.desc())
        )
        rows = (await session.execute(stmt)).all()
        out: dict[UUID, list[str]] = {}
        for superseder_id, content in rows:
            bucket = out.setdefault(superseder_id, [])
            if len(bucket) < 2:
                bucket.append(content or "")
        return out

    async def get_merge_history(
        self,
        fact_ids: Sequence[UUID],
        per_fact: int = 6,
        max_chars: int = 300,
        session: AsyncSession | None = None,
    ) -> dict[UUID, dict[str, Any]]:
        """K-6: the sources a sleep merge folded into each of ``fact_ids``.

        Maps a merged fact id to ``{"sources": [{"content", "learned_at"}],
        "dropped": n}``: one hop, newest ``learned_at`` first, at most
        ``per_fact`` sources (``dropped`` counts the older rest), content
        trimmed to ``max_chars`` and ``learned_at`` as a ``YYYY-MM-DD`` string.
        Facts without merge sources are absent.

        Only MERGE sources count, read from ``deactivation_reason = 'merged'``
        (stamped by the merge since 094, and on older merges by migration 098).
        A loser of a non-merge supersession is a stale belief, so it is never
        returned.
        """
        if not fact_ids:
            return {}
        if session is None:
            async with self.db.session() as session:
                return await self._get_merge_history_impl(fact_ids, per_fact, max_chars, session)
        return await self._get_merge_history_impl(fact_ids, per_fact, max_chars, session)

    async def _get_merge_history_impl(
        self, fact_ids: Sequence[UUID], per_fact: int, max_chars: int, session: AsyncSession
    ) -> dict[UUID, dict[str, Any]]:
        rows = await session.execute(
            text(
                """
                SELECT s.superseded_by AS merged_id, s.content, s.learned_at
                FROM heart.facts s
                JOIN heart.facts m ON m.id = s.superseded_by AND m.agent_id = :agent_id
                WHERE s.agent_id = :agent_id
                  AND s.active = false
                  AND s.deactivation_reason = 'merged'
                  AND s.superseded_by = ANY(CAST(:ids AS uuid[]))
                ORDER BY s.superseded_by, s.learned_at DESC, s.id DESC
                """
            ),
            {"agent_id": self.agent_id, "ids": [str(i) for i in fact_ids]},
        )
        out: dict[UUID, dict[str, Any]] = {}
        for merged_id, content, learned_at in rows:
            # A text() query returns asyncpg's own UUID type; key by uuid.UUID.
            hist = out.setdefault(UUID(str(merged_id)), {"sources": [], "dropped": 0})
            if len(hist["sources"]) >= per_fact:
                hist["dropped"] += 1
                continue
            body = " ".join((content or "").split())
            if len(body) > max_chars:
                body = body[: max_chars - 3].rstrip() + "..."
            hist["sources"].append({"content": body, "learned_at": learned_at.astimezone(UTC).date().isoformat()})
        return out

    async def get_sources(
        self, fact_ids: Sequence[UUID], session: AsyncSession | None = None
    ) -> dict[UUID, str | None]:
        """K-13: ``heart.facts.source`` for each of ``fact_ids`` (agent-scoped).

        For fact results that arrived without it (graph-reached facts), so the
        renderers can mark them like any other fact. Ids that are not this
        agent's facts are absent.
        """
        if not fact_ids:
            return {}
        stmt = select(Fact.id, Fact.source).where(Fact.agent_id == self.agent_id, Fact.id.in_(list(fact_ids)))
        if session is None:
            async with self.db.session() as session:
                rows = (await session.execute(stmt)).all()
        else:
            rows = (await session.execute(stmt)).all()
        return {fid: source for fid, source in rows}

    async def _find_similar_for_dedup(
        self,
        content: str,
        limit: int,
        session: AsyncSession,
        exclude_sources: Sequence[str] | None = None,
    ) -> list[FactSummary]:
        if not self.embeddings or (await vector_slot(session, self.agent_id)).watching:
            return []
        try:
            embedding = await self.embeddings.embed(content)
        except Exception:
            logger.warning("Embedding generation failed for dedup probe")
            return []

        embedding_str = "[" + ",".join(str(float(v)) for v in embedding) + "]"
        # Same ANN-horizon margin as _find_duplicate (codex P2) — filters
        # are post-applied to the approximate walk.
        await set_local_ef_search(session, 100)
        params: dict = {"embedding": embedding_str, "agent_id": self.agent_id, "limit": limit}
        # Codex r11: keep NULL-source (ordinary) rows INCLUDED — only rows whose
        # source is explicitly in exclude_sources are filtered out.
        exclude_clause = ""
        if exclude_sources:
            exclude_clause = "  AND (source IS NULL OR NOT (source = ANY(CAST(:excl AS text[])))) "
            params["excl"] = list(exclude_sources)
        sql = (await vector_slot(session, self.agent_id, embedding)).statement(
            "SELECT id, 1 - (@vector <=> CAST(:embedding AS vector)) AS similarity "
            "FROM heart.facts "
            "WHERE agent_id = :agent_id "
            "  AND active = true "
            "  AND @vector IS NOT NULL " + exclude_clause + "ORDER BY @vector <=> CAST(:embedding AS vector) "
            "LIMIT :limit"
        )
        rows = (await session.execute(sql, params)).all()
        if not rows:
            return []

        ids = [r.id for r in rows]
        sims = {r.id: float(r.similarity) for r in rows}
        fact_result = await session.execute(select(Fact).where(Fact.id.in_(ids)))
        facts = {f.id: f for f in fact_result.scalars().all()}

        return [
            FactSummary(
                id=f.id,
                content=f.content,
                category=f.category,
                subject=f.subject,
                confidence=1.0 if f.confidence is None else f.confidence,
                active=f.active if f.active is not None else True,
                score=sims.get(f.id),
                superseded_by=f.superseded_by,
                actionable=f.actionable,
                actionable_confidence=f.actionable_confidence,
                tags=list(f.tags or []),
                event_date=f.event_date,
                learned_at=f.learned_at,
                overrides_prior=bool(f.overrides_prior or False),  # R2.4
                source=f.source,  # K-13
                **_temporal_kwargs(f),
            )
            for fid in ids
            if (f := facts.get(fid)) is not None
        ]

    # ------------------------------------------------------------------
    # search()
    # ------------------------------------------------------------------

    async def search(
        self,
        query: str,
        limit: int = 10,
        category: str | None = None,
        active_only: bool = True,
        exclude_categories: list[str] | None = None,
        session: AsyncSession | None = None,
        variant_pairs: list[tuple[str, list[float] | None]] | None = None,
        date_window: DateWindow | None = None,
        include_categories: list[str] | None = None,
        require_keyword_hit: bool = False,
        penalty_limit: int | None = None,
        track_access: bool = True,
        stage_errors: dict[str, int] | None = None,
        stage_error_msgs: dict[str, str] | None = None,
        keyword_text: str | None = None,
        original_weighted: bool = False,
    ) -> list[FactSummary]:
        """Hybrid search over facts.

        Args:
            variant_pairs: F050 — when set with len > 1, routes through
                hybrid_search_multi for RRF fusion across query variants.
                Defaults to None (single-query path; backwards compatible).
            date_window: F075 L3 — when set, fuses the date-window retrieval
                leg into the results: via _rrf_merge_n over the merged facts,
                or, with ``date_leg_inline_rrf``, as a third list inside the
                vector/keyword merge (C-1).
            include_categories: restrict to these categories (plain IN). Symmetric
                to ``exclude_categories``; used by the Session Profile intent leg
                to search only tier-1 categories. Default None → no restriction.
            require_keyword_hit: only return docs the FTS leg matched (codex
                #574 r3 — the RRF missing-leg penalty is nearly free, so score
                floors cannot exclude vector-only nearest-neighbor noise).
                Forces the single-query path (variant fusion unsupported).
            track_access: when False, skip _fire_track_access so probe/canary
                paths do not inflate recall_count or refresh last_recalled_at.
            stage_errors / stage_error_msgs: optional caller maps. A failed
                query embedding (the search then runs keyword-only, on another
                score scale) is counted under ``fact_embed_fallback``.
            keyword_text: what the keyword leg matches instead of ``query``,
                which is still what is embedded. The Session Profile leg passes
                its lexical anchor here so a natural-language query does not
                add mandatory words under ``require_keyword_hit``. Single-query
                path only. Default None: the keyword leg matches ``query``.
            original_weighted: C-4, forwarded to ``hybrid_search_multi``: the
                original query (``variant_pairs[0]``) gets half the
                cross-variant weight. Variant path only; default False.
        """
        if session is None:
            async with self.db.session() as session:
                return await self._search(
                    query,
                    limit,
                    category,
                    active_only,
                    exclude_categories,
                    session,
                    variant_pairs,
                    date_window,
                    include_categories,
                    require_keyword_hit,
                    penalty_limit,
                    track_access=track_access,
                    stage_errors=stage_errors,
                    stage_error_msgs=stage_error_msgs,
                    keyword_text=keyword_text,
                    original_weighted=original_weighted,
                )
        return await self._search(
            query,
            limit,
            category,
            active_only,
            exclude_categories,
            session,
            variant_pairs,
            date_window,
            include_categories,
            require_keyword_hit,
            penalty_limit,
            track_access=track_access,
            stage_errors=stage_errors,
            stage_error_msgs=stage_error_msgs,
            keyword_text=keyword_text,
            original_weighted=original_weighted,
        )

    async def _search(
        self,
        query: str,
        limit: int,
        category: str | None,
        active_only: bool,
        exclude_categories: list[str] | None,
        session: AsyncSession,
        variant_pairs: list[tuple[str, list[float] | None]] | None = None,
        date_window: DateWindow | None = None,
        include_categories: list[str] | None = None,
        require_keyword_hit: bool = False,
        penalty_limit: int | None = None,
        track_access: bool = True,
        stage_errors: dict[str, int] | None = None,
        stage_error_msgs: dict[str, str] | None = None,
        keyword_text: str | None = None,
        original_weighted: bool = False,
    ) -> list[FactSummary]:
        # Which primary search runs (below): the inactive-facts scan, the
        # variant fusion, or the single-query hybrid. Only the variant fusion
        # carries its own vectors, so a failed base embed is a keyword-only
        # fallback on the other two, and on it only when no variant has one.
        use_variants = active_only and bool(variant_pairs) and len(variant_pairs) > 1 and not require_keyword_hit
        # Under the variant fusion the base query's vector feeds only the
        # date leg, so it is not computed when there is no window.
        embedding = None
        embed_exc: Exception | None = None
        if self.embeddings and (not use_variants or date_window is not None):
            try:
                embedding = await embed_query(self.embeddings, query, fail_fast=True)
            except Exception as exc:
                logger.warning("Embedding generation failed for fact search")
                embed_exc = exc

        if embed_exc is not None and not has_vector_input(use_variants, embedding, variant_pairs):
            note_stage_error(stage_errors, stage_error_msgs, "fact_embed_fallback", embed_exc)

        extra_where = ""
        extra_params: dict = {}
        if category:
            extra_where += " AND t.category = :category"
            extra_params["category"] = category
        if exclude_categories:
            # Tier 3: exclude Tier 1 categories from semantic search
            placeholders = ", ".join(f":exc_{i}" for i in range(len(exclude_categories)))
            extra_where += f" AND (t.category IS NULL OR t.category NOT IN ({placeholders}))"
            for i, cat in enumerate(exclude_categories):
                extra_params[f"exc_{i}"] = cat
        if include_categories:
            # Session Profile leg: restrict to these categories. Plain IN (no
            # NULL guard) — a NULL-category row is correctly excluded from an
            # include-list, unlike exclude's NULL-safe form. Added to extra_where
            # so it reaches BOTH the vector and FTS legs (shared filter_clauses).
            placeholders = ", ".join(f":inc_{i}" for i in range(len(include_categories)))
            extra_where += f" AND t.category IN ({placeholders})"
            for i, cat in enumerate(include_categories):
                extra_params[f"inc_{i}"] = cat

        # Note: hybrid_search always applies active=true filter.
        # For active_only=False, we need a different approach.
        if not active_only:
            # F050 routing: active_only=False bypasses hybrid_search; variants ignored
            # on this path. If variant routing is needed here, wire hybrid_search_multi
            # similarly to the active_only=True path below.
            # Override the default active filter by using raw search
            # The hybrid_search helper always filters active=true,
            # so for inactive facts we do a simpler query.
            return await self._search_all(query, embedding, limit, category, session)

        # Codex r2 (#581): the F075 date fusion below treats the primary leg
        # as a ranked list, so the primary must be retained at a FIXED depth
        # or a fact at primary rank 10 reads as "missing" when limit=2 and
        # as rank 10 when limit=20 — a missing->better-rank transition the
        # cap cannot cover (it only clamps ranks ABOVE the penalty).
        # penalty_limit + 1, not penalty_limit: the boundary rank drifts at
        # exactly penalty_limit.
        primary_limit = max(penalty_limit + 1, limit) if penalty_limit is not None else limit

        # C-1: with date_leg_inline_rrf the date leg is fetched first and fused
        # inside the per-type merge below (inside each variant's merge under
        # expansion) as one more weighted list, instead of as the second RRF
        # layer after it. An empty leg adds no list.
        inline_date = date_window is not None and bool(getattr(self._settings, "date_leg_inline_rrf", False))
        date_kwargs: dict = {}
        if inline_date and embedding is not None:
            date_leg = await self._date_window_leg(session, embedding, date_window, self._settings.date_leg_k)
            if date_leg:
                date_kwargs = {"date_ranked": date_leg, "date_weight": self._settings.date_leg_rrf_weight}

        if use_variants:
            results = await hybrid_search_multi(
                session=session,
                table="heart.facts",
                queries=variant_pairs,
                agent_id=self.agent_id,
                extra_where=extra_where,
                extra_params=extra_params,
                limit=primary_limit,
                penalty_limit=penalty_limit,
                any_word_fallback=True,
                original_weighted=original_weighted,
                **date_kwargs,
            )
        else:
            results = await hybrid_search(
                session=session,
                table="heart.facts",
                embedding=embedding,
                query_text=query if keyword_text is None else keyword_text,
                agent_id=self.agent_id,
                extra_where=extra_where,
                extra_params=extra_params,
                limit=primary_limit,
                require_keyword_hit=require_keyword_hit,
                penalty_limit=penalty_limit,
                any_word_fallback=True,
                **date_kwargs,
            )

        # F075 L3: fuse the date-window leg (position-based RRF). Present only when
        # the caller parsed a window and we have a query embedding. Empty leg is a
        # no-op, so this preserves today's ordering when the window finds nothing.
        # A window with no embedding because the base embed failed is a skipped
        # leg, not an empty one, so it is counted, even when the variant fusion
        # above ran with vectors.
        if date_window is not None and embedding is None and embed_exc is not None:
            note_stage_error(stage_errors, stage_error_msgs, "date_window", embed_exc, cause="embedding unavailable")
        if date_window is not None and embedding is not None and not inline_date:
            from nous.heart.search import _resolve_rrf_k, _rrf_merge_n

            k_leg = self._settings.date_leg_k if self._settings else 15
            date_leg = await self._date_window_leg(session, embedding, date_window, k_leg)
            if date_leg:
                # Codex P2 (#581): the date-window fusion is a THIRD merge on
                # this path and was the only one left unpinned, so temporal
                # fact queries kept rescoring with the caller's limit.
                if penalty_limit is not None:
                    results = _rrf_merge_n(
                        [results, date_leg],
                        _resolve_rrf_k(),
                        penalty_limit,
                        return_limit=limit,
                        cap_ranks_at_penalty=True,
                    )
                else:
                    results = _rrf_merge_n([results, date_leg], _resolve_rrf_k(), limit)

        # The over-fetch above is an input to the fusion only; the caller
        # still gets `limit`. No-op when unpinned (primary_limit == limit).
        results = results[:limit]

        if not results:
            return []

        ids = [r[0] for r in results]
        scores = {r[0]: r[1] for r in results}

        fact_result = await session.execute(select(Fact).where(Fact.id.in_(ids)))
        facts = {f.id: f for f in fact_result.scalars().all()}

        summaries = [
            FactSummary(
                id=f.id,
                content=f.content,
                category=f.category,
                subject=f.subject,
                confidence=1.0 if f.confidence is None else f.confidence,
                active=f.active if f.active is not None else True,
                score=scores.get(f.id),
                superseded_by=f.superseded_by,
                actionable=f.actionable,
                actionable_confidence=f.actionable_confidence,
                tags=list(f.tags or []),
                event_date=f.event_date,  # F075
                learned_at=f.learned_at,
                overrides_prior=bool(f.overrides_prior or False),  # R2.4
                source=f.source,  # K-13
                **_temporal_kwargs(f),
            )
            for fid in ids
            if (f := facts.get(fid)) is not None
        ]

        # F027: Apply supersession filter and fire access tracking
        summaries = self.apply_supersession_filter(summaries)
        if track_access:
            self._fire_track_access([s.id for s in summaries])
        return summaries

    async def _search_all(
        self,
        query: str,
        embedding: list[float] | None,
        limit: int,
        category: str | None,
        session: AsyncSession,
    ) -> list[FactSummary]:
        """Search all facts including inactive (no active filter).

        Uses RRF (Reciprocal Rank Fusion) for hybrid search — same approach
        as hybrid_search() but intentionally omits the active=true filter so
        superseded/inactive facts are included.
        """
        from nous.heart.search import _resolve_rrf_k, _resolve_vector_weight, _rrf_merge

        vw = _resolve_vector_weight()
        rrf_k = _resolve_rrf_k()

        params: dict = {
            "agent_id": self.agent_id,
            "query_text": query,
            "limit": limit,
            "limit_expanded": limit * 3,
        }
        filter_extra = ""
        if category:
            filter_extra = "AND t.category = :category"
            params["category"] = category

        vector_results: list[tuple] = []
        keyword_results: list[tuple] = []

        if embedding is not None:
            params["query_embedding"] = "[" + ",".join(str(float(v)) for v in embedding) + "]"
            await set_local_ef_search(session, VECTOR_LEG_EF_SEARCH, max_scan_tuples=VECTOR_LEG_MAX_SCAN_TUPLES)
            vector_sql = (await vector_slot(session, self.agent_id, embedding)).statement(f"""
                SELECT t.id, 1 - (t.@vector <=> CAST(:query_embedding AS vector)) AS score
                FROM heart.facts t
                WHERE t.@vector IS NOT NULL
                  AND t.agent_id = :agent_id {filter_extra}
                ORDER BY t.@vector <=> CAST(:query_embedding AS vector)
                LIMIT :limit_expanded
            """)
            result = await session.execute(vector_sql, params)
            vector_results = [(row.id, float(row.score)) for row in result.all()]

        keyword_sql = text(f"""
            SELECT t.id,
                ts_rank_cd(t.search_tsv, plainto_tsquery('english', :query_text))
                / (1.0 + ts_rank_cd(t.search_tsv, plainto_tsquery('english', :query_text))) AS score
            FROM heart.facts t
            WHERE t.search_tsv @@ plainto_tsquery('english', :query_text)
              AND t.agent_id = :agent_id {filter_extra}
            ORDER BY score DESC, t.id
            LIMIT :limit_expanded
        """)
        result = await session.execute(keyword_sql, params)
        keyword_results = [(row.id, float(row.score)) for row in result.all()]

        if embedding is None:
            ranked = keyword_results[:limit]
        else:
            ranked = _rrf_merge(vector_results, keyword_results, rrf_k, vw, limit)

        if not ranked:
            return []

        ids = [r[0] for r in ranked]
        scores = {r[0]: r[1] for r in ranked}

        fact_result = await session.execute(select(Fact).where(Fact.id.in_(ids)))
        facts = {f.id: f for f in fact_result.scalars().all()}

        summaries = [
            FactSummary(
                id=f.id,
                content=f.content,
                category=f.category,
                subject=f.subject,
                confidence=1.0 if f.confidence is None else f.confidence,
                active=f.active if f.active is not None else True,
                score=scores.get(f.id),
                superseded_by=f.superseded_by,
                actionable=f.actionable,
                actionable_confidence=f.actionable_confidence,
                tags=list(f.tags or []),
                event_date=f.event_date,  # F075
                learned_at=f.learned_at,
                overrides_prior=bool(f.overrides_prior or False),  # R2.4
                source=f.source,  # K-13
                **_temporal_kwargs(f),
            )
            for fid in ids
            if (f := facts.get(fid)) is not None
        ]

        # F027: Apply supersession filter and fire access tracking
        summaries = self.apply_supersession_filter(summaries)
        self._fire_track_access([s.id for s in summaries])
        return summaries

    async def _date_window_leg(
        self,
        session: AsyncSession,
        embedding: list[float],
        window: DateWindow,
        limit: int,
    ) -> list[tuple[UUID, float]]:
        """F075 L3: in-window active dated facts, ranked by cosine to the query.

        Returns (id, cosine) tuples ordered best-first. Ranking is cosine-to-query
        (relevance within the window), never date-distance alone.
        """
        qvec = "[" + ",".join(str(float(v)) for v in embedding) + "]"
        # Raise HNSW ef_search well above :limit: the agent/date/active predicates
        # are post-applied to the approximate walk, so a selective date window can
        # otherwise evict the in-window rows from the candidate set (codex P2).
        # No max_scan_tuples cap, unlike the hybrid legs: this leg exists to
        # rescue in-window facts that sit far from the query vector, so the
        # iterative scan may run to pgvector's default tuple budget to fill
        # :limit. Every later retrieval leg sets its own cap.
        await set_local_ef_search(session, VECTOR_LEG_EF_SEARCH)
        # temporal_read_intervals_enabled: a fact whose interval overlaps the window (an open state has no end).
        if getattr(self._settings, "temporal_read_intervals_enabled", False) is True:
            in_window = (
                "t.valid_from IS NOT NULL AND t.valid_from <= :hi AND COALESCE(t.valid_to, DATE 'infinity') >= :lo"
            )
        else:
            in_window = "t.event_date IS NOT NULL AND t.event_date BETWEEN :lo AND :hi"
        sql = (await vector_slot(session, self.agent_id, embedding)).statement(f"""
            SELECT t.id, 1 - (t.@vector <=> CAST(:qvec AS vector)) AS score
            FROM heart.facts t
            WHERE t.agent_id = :agent_id
              AND t.active = true
              AND {in_window}
              AND t.@vector IS NOT NULL
            ORDER BY t.@vector <=> CAST(:qvec AS vector)
            LIMIT :limit
        """)
        result = await session.execute(
            sql,
            {
                "agent_id": self.agent_id,
                "qvec": qvec,
                "lo": window.start,
                "hi": window.end,
                "limit": limit,
            },
        )
        return [(row.id, float(row.score)) for row in result.all()]

    # ------------------------------------------------------------------
    # list_all() — F021 dashboard browse mode
    # ------------------------------------------------------------------

    async def list_all(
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
        """Return paginated facts without search. Used by dashboard browse mode."""
        if session is None:
            async with self.db.session() as session:
                return await self._list_all(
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
        return await self._list_all(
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

    async def _list_all(
        self,
        limit: int,
        offset: int,
        category: str | None,
        active_only: bool,
        confidence_min: float | None,
        date_from: str | None,
        date_to: str | None,
        sort: str,
        order: str,
        session: AsyncSession,
    ) -> tuple[list[FactSummary], int]:
        from sqlalchemy import func as sa_func

        conditions = [Fact.agent_id == self.agent_id]
        if active_only:
            conditions.append(Fact.active == True)  # noqa: E712
        if category:
            conditions.append(Fact.category == category)
        if confidence_min is not None:
            conditions.append(Fact.confidence >= confidence_min)
        if date_from:
            conditions.append(Fact.created_at >= date_from)
        if date_to:
            conditions.append(Fact.created_at <= date_to)

        # Count
        count_q = select(sa_func.count()).select_from(Fact).where(*conditions)
        total = (await session.execute(count_q)).scalar() or 0

        # Sort — VALIDATE against allowlist to prevent attribute injection
        ALLOWED_SORTS = {"created_at", "confidence", "category", "subject"}
        if sort not in ALLOWED_SORTS:
            sort = "created_at"
        if order not in ("asc", "desc"):
            order = "desc"
        sort_col = getattr(Fact, sort)
        order_clause = sort_col.desc() if order == "desc" else sort_col.asc()

        # Fetch
        q = select(Fact).where(*conditions).order_by(order_clause).limit(limit).offset(offset)
        result = await session.execute(q)
        facts = list(result.scalars().all())

        # F047: FactSummary now carries tags + actionable; keep this site
        # in sync with _search / _search_all / _list_by_category.
        summaries = [
            FactSummary(
                id=f.id,
                content=f.content,
                category=f.category,
                subject=f.subject,
                confidence=1.0 if f.confidence is None else f.confidence,
                active=f.active if f.active is not None else True,
                actionable=f.actionable,
                actionable_confidence=f.actionable_confidence,
                tags=list(f.tags or []),
                event_date=f.event_date,  # F075
                learned_at=f.learned_at,
                overrides_prior=bool(f.overrides_prior or False),  # R2.4
                source=f.source,  # K-13
                **_temporal_kwargs(f),
            )
            for f in facts
        ]
        return summaries, total

    # ------------------------------------------------------------------
    # count_stale() — F034: Heartbeat health check
    # ------------------------------------------------------------------

    async def count_stale(self, older_than_days: int = 30, session: AsyncSession | None = None) -> int:
        """Count active facts not updated in N days."""
        if session is None:
            async with self.db.session() as session:
                return await self._count_stale(older_than_days, session)
        return await self._count_stale(older_than_days, session)

    async def _count_stale(self, older_than_days: int, session: AsyncSession) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
        result = await session.execute(
            select(func.count())
            .select_from(Fact)
            .where(Fact.agent_id == self.agent_id)
            .where(Fact.active == True)  # noqa: E712
            .where(Fact.updated_at < cutoff)
        )
        return result.scalar() or 0

    # ------------------------------------------------------------------
    # get_current() — P3-5: recursive CTE
    # ------------------------------------------------------------------

    async def get_current(self, fact_id: UUID, session: AsyncSession | None = None) -> FactDetail:
        """Follow superseded_by chain to find current version of a fact.

        A detected supersession cycle is repaired in place; with a caller-provided
        session the repair is flushed and the caller owns the commit.
        """
        if session is None:
            async with self.db.session() as session:
                result = await self._get_current(fact_id, session)
                await session.commit()
                return result
        return await self._get_current(fact_id, session)

    async def _get_current(self, fact_id: UUID, session: AsyncSession) -> FactDetail:
        # Iterative chain walk: run a depth<100 path-guarded CTE from current_id
        # each iteration. A NULL-tip row → done (healthy chain). A depth-exhausted
        # CTE with no NULL tip → restart from the deepest visited row. A Python-side
        # visited set guards cross-restart cycles (A→…→B after 100 links → B already
        # in visited → repair). Intra-CTE cycles (superseded_by IN path) go to the
        # existing latest-learned cycle repair. Restarts are capped at 100 (≈10k-link
        # chains before ValueError).
        _tip_sql = text("""
            WITH RECURSIVE chain AS (
                SELECT id, superseded_by, 1 AS depth, ARRAY[id]::uuid[] AS path
                FROM heart.facts
                WHERE id = :start_id AND agent_id = :agent_id
                UNION ALL
                SELECT f.id, f.superseded_by, c.depth + 1, c.path || f.id
                FROM heart.facts f
                JOIN chain c ON f.id = c.superseded_by
                WHERE NOT (f.id = ANY(c.path))
                  AND c.depth < 100
            )
            SELECT id FROM chain WHERE superseded_by IS NULL
        """)
        _diag_sql = text("""
            WITH RECURSIVE chain AS (
                SELECT id, superseded_by, learned_at, 1 AS depth,
                       ARRAY[id]::uuid[] AS path
                FROM heart.facts WHERE id = :start_id AND agent_id = :agent_id
                UNION ALL
                SELECT f.id, f.superseded_by, f.learned_at, c.depth + 1,
                       c.path || f.id
                FROM heart.facts f JOIN chain c ON f.id = c.superseded_by
                WHERE NOT (f.id = ANY(c.path))
                  AND c.depth < 100
            )
            SELECT id, learned_at, superseded_by,
                   (superseded_by IS NOT NULL
                    AND superseded_by = ANY(path)) AS is_cycle
            FROM chain ORDER BY depth DESC LIMIT 1
        """)
        _winner_sql = text("""
            WITH RECURSIVE chain AS (
                SELECT id, superseded_by, learned_at, 1 AS depth,
                       ARRAY[id]::uuid[] AS path
                FROM heart.facts WHERE id = :start_id AND agent_id = :agent_id
                UNION ALL
                SELECT f.id, f.superseded_by, f.learned_at, c.depth + 1,
                       c.path || f.id
                FROM heart.facts f JOIN chain c ON f.id = c.superseded_by
                WHERE NOT (f.id = ANY(c.path))
                  AND c.depth < 100
            )
            SELECT id FROM chain ORDER BY learned_at DESC NULLS LAST LIMIT 1
        """)

        visited: set[UUID] = set()
        current_id = fact_id
        max_restarts = 100

        for _restart in range(max_restarts + 1):
            params = {"start_id": current_id, "agent_id": self.agent_id}

            result = await session.execute(_tip_sql, params)
            row = result.first()
            if row is not None:
                # Healthy path: CTE found the NULL-tip row.
                current_fact = await self._get_fact_orm(row.id, session)
                if current_fact is None:
                    raise ValueError(f"Current fact for {fact_id} not found")
                return self._to_detail(current_fact)

            # No NULL-tip — depth-exhausted or intra-CTE cycle.
            diag_rows = await session.execute(_diag_sql, params)
            deepest = diag_rows.first()
            if deepest is None:
                raise ValueError(f"Fact {fact_id} not found")

            if deepest.is_cycle or deepest.id in visited:
                # True intra-CTE cycle OR cross-restart cycle detected.
                # Repair: pick latest-learned member, null superseded_by + reactivate.
                if deepest.id in visited:
                    # Cross-restart cycle: the cycle spans >100 links so _winner_sql
                    # (a 100-depth CTE from the current restart point) may exclude the
                    # true latest-learned member.  Select over the full visited set
                    # which covers all restart endpoints accumulated so far.
                    winner_rows = await session.execute(
                        text("""
                            SELECT id FROM heart.facts
                            WHERE agent_id = :agent_id
                              AND id::text = ANY(:visited_strs)
                            ORDER BY learned_at DESC NULLS LAST, id DESC
                            LIMIT 1
                        """),
                        {
                            "agent_id": self.agent_id,
                            "visited_strs": [str(v) for v in visited],
                        },
                    )
                else:
                    # Intra-CTE cycle: the whole cycle fits within the 100-node
                    # window; the CTE-based winner correctly covers all members.
                    winner_rows = await session.execute(_winner_sql, params)
                tip = winner_rows.first()
                if tip is None:
                    raise ValueError(f"Fact {fact_id} not found")
                winner = await self._get_fact_orm(tip.id, session)
                if winner is None:
                    raise ValueError(f"Cycle winner {tip.id} not found for fact {fact_id}")
                logger.warning(
                    "Supersession CYCLE detected at fact %s — breaking: winner %s",
                    fact_id,
                    tip.id,
                )
                winner.superseded_by = None
                winner.active = True
                winner.deactivated_at = None
                winner.deactivation_reason = None
                await session.flush()
                return self._to_detail(winner)

            # Depth-exhausted, acyclic so far — restart from deepest visited row.
            visited.add(deepest.id)
            current_id = deepest.id

        raise ValueError(f"supersession chain exceeds walk bound ({max_restarts} restarts)")

    # ------------------------------------------------------------------
    # deactivate()
    # ------------------------------------------------------------------

    async def deactivate(
        self,
        fact_id: UUID,
        session: AsyncSession | None = None,
        *,
        reason: FactDeactivationReason = "removed",
    ) -> None:
        """Soft-delete a fact. ``reason`` is recorded on the row."""
        if session is None:
            async with self.db.session() as session:
                await self._deactivate(fact_id, session, reason=reason)
                await session.commit()
                return
        await self._deactivate(fact_id, session, reason=reason)

    async def _deactivate(
        self,
        fact_id: UUID,
        session: AsyncSession,
        *,
        reason: FactDeactivationReason = "removed",
    ) -> None:
        await self._lock_agent(session)  # exact-day dates: the agent's writers one at a time
        fact = await self._get_fact_orm(fact_id, session)
        if fact is None:
            raise ValueError(f"Fact {fact_id} not found")
        mark_fact_inactive(fact, reason)
        await session.flush()

    async def set_tag(self, fact_id: UUID, tag: str, present: bool, session: AsyncSession | None = None) -> None:
        """Add or remove a tag on a fact's tags ARRAY (idempotent)."""
        if session is None:
            async with self.db.session() as session:
                await self._set_tag(fact_id, tag, present, session)
                await session.commit()
                return
        await self._set_tag(fact_id, tag, present, session)

    async def _set_tag(self, fact_id: UUID, tag: str, present: bool, session: AsyncSession) -> None:
        fact = await self._get_fact_orm(fact_id, session)
        if fact is None:
            raise ValueError(f"Fact {fact_id} not found")
        tags = list(fact.tags or [])
        if present:
            if tag not in tags:
                tags.append(tag)
        else:
            tags = [t for t in tags if t != tag]
        # Reassign a new list: ARRAY(Text) is not a Mutable type, so in-place
        # append/remove would not be flushed by the ORM.
        fact.tags = tags
        await session.flush()

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _get_fact_orm(self, fact_id: UUID, session: AsyncSession) -> Fact | None:
        """Fetch Fact ORM scoped by agent_id."""
        result = await session.execute(select(Fact).where(Fact.id == fact_id).where(Fact.agent_id == self.agent_id))
        return result.scalars().first()

    def _to_detail(self, fact: Fact) -> FactDetail:
        """Convert ORM Fact to FactDetail DTO."""
        return FactDetail(
            id=fact.id,
            agent_id=fact.agent_id,
            content=fact.content,
            category=fact.category,
            subject=fact.subject,
            confidence=1.0 if fact.confidence is None else fact.confidence,
            source=fact.source,
            source_episode_id=fact.source_episode_id,
            source_decision_id=fact.source_decision_id,
            learned_at=fact.learned_at,
            last_confirmed=fact.last_confirmed,
            confirmation_count=fact.confirmation_count or 0,
            superseded_by=fact.superseded_by,
            contradiction_of=fact.contradiction_of,
            active=fact.active if fact.active is not None else True,
            tags=fact.tags or [],
            created_at=fact.created_at,
            actionable=fact.actionable,
            actionable_confidence=fact.actionable_confidence,
            event_date=fact.event_date,  # F075
            overrides_prior=bool(fact.overrides_prior or False),  # R2.4
            **_temporal_kwargs(fact),
        )

    # ------------------------------------------------------------------
    # find_contradiction_candidates() — F031
    # ------------------------------------------------------------------

    async def find_contradiction_candidates(
        self,
        limit: int = 10,
        session: AsyncSession | None = None,
    ) -> list[dict]:
        """Find active fact pairs with same subject and high embedding similarity.

        Returns dicts with: fact1_id, fact2_id, content1, content2, date1, date2, subject, category, similarity.
        These are contradiction candidates that slipped past write-time detection.
        Uses similarity range 0.75-0.95 (below 0.75 is unrelated, above 0.95 is near-dupe).
        """
        if session is None:
            async with self.db.session() as session:
                return await self._find_contradiction_candidates(limit, session)
        return await self._find_contradiction_candidates(limit, session)

    @staticmethod
    def _f031_state(f: Any) -> tuple:
        """What an F031 judgment of ``f`` rests on: its text, dates and slot."""
        return tuple(getattr(f, c) for c in _F031_STATE_COLS)

    def same_interval(self, rows: Iterable[Any]) -> bool:
        """Exact-day dates: rows a merge may combine, all with one interval (all undated counts as one).
        A merged fact keeps one interval, so a merge of different ones would erase a boundary.
        True with the switch off."""
        return not self._exact_days_on() or one_interval(list(rows))

    def f031_refuses(self, pair: dict, rows: list[Any] | None, action: str | None = None) -> bool:
        """Exact-day dates: True when F031 must not supersede, merge or remove ``pair``, given its
        fresh ``rows`` (``current_pair``): a row is gone or changed since the candidate query, or the
        pair carries a date and is not comparable, which takes the same interval and the same
        (subject_key, attribute_key) slot. Two open states with different starts, or a visit inside a
        state, so stay active. With the judged ``action``, a comparable dated pair also needs that
        verdict's own evidence: a MERGE the same claim in both texts (the same ``_claim_tokens``: case and
        punctuation aside, a number's sign, currency, decimal point and % kept; the dedup tiebreaker is
        a model call that fails open, so not a gate), a SUPERSEDE displacement evidence and a REMOVE
        independent grounds. Quito and Lima from one start in one slot so stay active. An undated pair
        is judged as on main. Always False with the switch off."""
        if not self._exact_days_on():
            return False
        if rows is None:
            return True
        a, b = rows
        if "state1" in pair and (pair["state1"], pair["state2"]) != (self._f031_state(a), self._f031_state(b)):
            return True
        if period(a).valid_from is None and period(b).valid_from is None:
            return False
        slot = (a.subject_key, a.attribute_key)
        # Unlike a merge (same_interval), F031 also needs the same full (subject_key, attribute_key) slot.
        if not (one_interval([a, b]) and all(slot) and slot == (b.subject_key, b.attribute_key)):
            return True
        if action == "MERGE":
            return _claim_tokens(a.content) != _claim_tokens(b.content)
        # shortcut: no row carries displacement evidence (a correction naming the old claim, W item 2) or grounds
        # to remove one independent of the pair, so a dated SUPERSEDE or REMOVE keeps both; read them here once
        # they exist.
        return action is not None and action != "KEEP_BOTH"

    async def record_f031_skip(self, pair: dict) -> None:
        """Exact-day dates: a judged ``pair`` refused on dates gets an ``f031_period_skip`` record, so it is not
        judged again until its texts, dates or slot change, the rule changes or the record expires."""
        if "period_key" not in pair:
            return
        async with self.db.session() as session:
            await self._emit_event(
                session,
                "f031_period_skip",
                {"key": pair["period_key"], "fact1_id": str(pair["fact1_id"]), "fact2_id": str(pair["fact2_id"])},
            )
            await session.commit()

    async def current_pair(self, id1: UUID, id2: UUID) -> list[Fact] | None:
        """F031: re-read a candidate pair just before it is judged.

        Returns both rows, or None when either is gone, inactive or already
        superseded (an earlier pair in the same batch may have resolved it).
        """
        async with self.db.session() as session:
            rows = [await self._get_fact_orm(fid, session) for fid in (id1, id2)]
        if any(r is None or r.active is False or r.superseded_by is not None for r in rows):
            return None
        return rows

    async def _find_contradiction_candidates(
        self,
        limit: int,
        session: AsyncSession,
    ) -> list[dict]:
        exact_days = self._exact_days_on()
        # Exact-day dates: intervals that share no day leave the pair out with S off too.
        params: dict = {
            "agent_id": self.agent_id,
            "limit": limit,
            "temporal": self._temporal_supersession_on() or exact_days,
        }
        period_cols = offset_clause = skip_clause = ""
        tie_order = ""
        if exact_days:
            # A pair once found to name different periods is skipped before LIMIT until either
            # fact's text or dates, or the rule, change; the key covers all of them.
            # A pair once found unfit for judgment is skipped before LIMIT until either fact's text, dates
            # or slot change, the rule changes, or the record expires; the key covers all of them.
            key_inputs = ", ".join(f"COALESCE({f}.{c}::text, '')" for f in ("f1", "f2") for c in _F031_STATE_COLS)
            period_key = f"md5(concat_ws('|', CAST(:period_rule AS text), f1.id::text, f2.id::text, {key_inputs}))"
            params["period_rule"] = _F031_PERIOD_RULE
            params["period_skip_days"] = _F031_PERIOD_SKIP_DAYS
            period_cols = (
                ", ".join(f"{f}.{c} AS {c}{n}" for n, f in ((1, "f1"), (2, "f2")) for c in _F031_STATE_COLS[1:])
                + f", {period_key} AS period_key,"
            )
            # NOT IN over an uncorrelated set, so the keys are hashed once a query; a correlated NOT EXISTS
            # took a nested loop under asyncpg's generic plan, a full pass over the skips per candidate pair.
            skip_clause = f"""
              AND {period_key} NOT IN (
                  SELECT e.data->>'key' FROM nous_system.events e
                  WHERE e.agent_id = :agent_id
                    AND e.event_type = 'f031_period_skip'
                    AND e.created_at > now() - (:period_skip_days * interval '1 day')
                    AND e.data->>'key' IS NOT NULL
              )"""
            offset_clause = "OFFSET :offset"
            tie_order = ", f1.id, f2.id"
        # F031 re-check cooldown: skip pairs resolved within the cooldown window
        # so genuine-KEEP_BOTH pairs aren't re-resolved every sleep cycle (wasted
        # LLM calls + LIMIT-slot starvation). Reuses the persisted resolution
        # events — no new table. After the window the pair is reconsidered.
        # BEST-EFFORT BY DESIGN: this is an optimization, not a correctness gate.
        # The f031 event is written fire-and-forget (sleep_handler), so a lost
        # event (crash before the task runs, or insert failure) simply means the
        # pair is re-processed once more next cycle — re-resolved KEEP_BOTH
        # (idempotent) and the event re-written. It can never produce a wrong
        # result, only momentarily revert to the pre-cooldown re-processing it
        # reduces; not worth synchronizing the background event write to harden.
        cooldown_days = (
            getattr(self._settings, "contradiction_recheck_cooldown_days", 30) if self._settings is not None else 30
        )
        cooldown_clause = ""
        if cooldown_days and cooldown_days > 0:
            params["cooldown_days"] = int(cooldown_days)
            cooldown_clause = """
              AND NOT EXISTS (
                  SELECT 1 FROM nous_system.events e
                  WHERE e.agent_id = :agent_id
                    AND e.event_type IN ('f031_contradiction_resolution', 'f031_merge')
                    AND e.created_at > now() - (:cooldown_days * interval '1 day')
                    -- Only cool down verdicts a re-run would repeat. Truncation-
                    -- downgraded merges (raw_action='MERGE') must still retry —
                    -- they are mergeable and now succeed under the 1000-token cap,
                    -- so they should NOT be suppressed by the cooldown. A MERGE
                    -- downgraded because a source is a tier-1 fact is a genuine
                    -- keep-both too, it would be downgraded again next cycle. So
                    -- is a MERGE the sleep handler aborted (its merged content
                    -- confirmed a third fact, or the merged fact lost its own
                    -- write-time scan), the same content would abort again.
                    AND (
                        (e.event_type = 'f031_contradiction_resolution'
                         AND (e.data->>'raw_action' = 'KEEP_BOTH'
                              OR e.data->>'downgraded_tier1' = 'true'))
                        OR (e.event_type = 'f031_merge'
                            AND e.data->>'outcome' IN ('merge_confirmed_third_fact', 'merge_target_inactive'))
                    )
                    AND (
                        (e.data->>'fact1_id' = f1.id::text AND e.data->>'fact2_id' = f2.id::text)
                        OR (e.data->>'fact1_id' = f2.id::text AND e.data->>'fact2_id' = f1.id::text)
                    )
              )"""
        sql = (await vector_slot(session, self.agent_id)).statement(f"""
            SELECT f1.id AS fact1_id, f2.id AS fact2_id,
                   f1.content AS content1, f2.content AS content2,
                   {period_cols}
                   -- Codex r8: learned_at, not created_at -- the statement-order
                   -- resolver prompt (and all Gate-1 order semantics) key on
                   -- learned_at. A backfilled/imported fact's created_at is
                   -- insertion time, which can differ from when the statement
                   -- was actually made, letting the resolver supersede the
                   -- real later correction based on the wrong clock.
                   f1.learned_at AS date1, f2.learned_at AS date2,
                   f1.subject AS subject, f1.category AS category,
                   1 - (f1.@vector <=> f2.@vector) AS similarity
            FROM heart.facts f1
            JOIN heart.facts f2 ON f1.agent_id = f2.agent_id
              AND f1.id < f2.id
              AND f2.active = true
              AND f2.@vector IS NOT NULL
              AND f2.subject IS NOT NULL
              -- Codex r7 (F086): exemplar facts share the same subject (the
              -- utterance's first 200 chars) across different labels by design, so
              -- same-subject/different-label pairs land in this 0.75-0.95 band.
              -- (Kept free of colon-prefixed word/number tokens on purpose --
              -- SQLAlchemy text() parses those as bind params even inside a SQL
              -- comment.) The write-time guards preserve these variants; the sleep
              -- sweep must not undo that. Exclude exemplars on BOTH sides -- an
              -- exemplar may neither be resolved nor serve as the resolving
              -- counterpart against a normal fact. IS DISTINCT FROM keeps
              -- NULL-source normal facts in scope.
              AND f2.source IS DISTINCT FROM 'exemplar_extractor'
              -- Nor an outside fact, on either side: it changes no other fact, and is not merged into one.
              AND f2.source IS DISTINCT FROM 'outside_report'
              AND LOWER(f1.subject) = LOWER(f2.subject)
              -- Flag S (bound as temporal, false when off) leaves out pairs
              -- whose intervals share no day, such as a late arrival S closed
              -- beside the stored fact, and two one-day events on different
              -- days (the F075 rule, kept even where valid_from is missing).
              AND NOT (CAST(:temporal AS boolean) AND (
                  (f1.valid_from IS NOT NULL AND f2.valid_from IS NOT NULL
                   AND (COALESCE(f1.valid_to, DATE 'infinity') < f2.valid_from
                        OR COALESCE(f2.valid_to, DATE 'infinity') < f1.valid_from))
                  OR (f1.event_date IS NOT NULL AND f2.event_date IS NOT NULL
                      AND f1.event_date <> f2.event_date)))
              AND 1 - (f1.@vector <=> f2.@vector) > 0.75
              AND 1 - (f1.@vector <=> f2.@vector) < 0.95
            WHERE f1.agent_id = :agent_id
              AND f1.active = true
              AND f1.@vector IS NOT NULL
              AND f1.subject IS NOT NULL
              AND f1.source IS DISTINCT FROM 'exemplar_extractor'
              AND f1.source IS DISTINCT FROM 'outside_report'
              {cooldown_clause}
              {skip_clause}
            ORDER BY similarity DESC{tie_order}
            LIMIT :limit {offset_clause}
        """)
        if not exact_days:
            rows = (await session.execute(sql, params)).all()
        else:
            rows = await self._candidate_pages(sql, params, limit, session)
        pairs = []
        for row in rows[:limit]:
            pair = {
                "fact1_id": row.fact1_id,
                "fact2_id": row.fact2_id,
                "content1": row.content1,
                "content2": row.content2,
                "date1": row.date1,
                "date2": row.date2,
                "subject": row.subject,
                "category": row.category,
                "similarity": float(row.similarity),
            }
            if exact_days:  # what the judgment rests on, checked again on the fresh rows (f031_refuses)
                pair["state1"], pair["state2"] = (self._f031_state(s) for s in self._f031_sides(row))
                pair["period_key"] = row.period_key
            pairs.append(pair)
        return pairs

    @staticmethod
    def _f031_sides(r: Any) -> list[SimpleNamespace]:
        """The two facts of a candidate row, with the columns ``_f031_state`` reads."""
        return [SimpleNamespace(**{c: getattr(r, f"{c}{n}") for c in _F031_STATE_COLS}) for n in (1, 2)]

    async def _candidate_pages(self, sql: Any, params: dict, limit: int, session: AsyncSession) -> list:
        """Exact-day dates: F031 candidates without the pairs no verdict may act on, dropped before
        judgment: pairs naming different event periods (a SUPERSEDE, MERGE or REMOVE verdict would lose
        one of two real events) and dated pairs ``f031_refuses``. A dropped pair's slot is refilled from
        the next page, and the pair gets an ``f031_period_skip`` record (not a verdict) that keeps it out
        of later cycles until its texts, dates or slot change, the rule changes or the record expires.
        A record lost to a failed write costs only a re-read next cycle.
        shortcut: at most _F031_PERIOD_PAGES pages a cycle; later cycles move past the recorded pairs."""
        started = time.monotonic()
        rows: list = []
        skipped: list = []
        params["offset"] = 0
        pages = 0
        cap_hit = False
        for pages in range(1, _F031_PERIOD_PAGES + 1):
            page = (await session.execute(sql, params)).all()
            for r in page:
                one, two = self._f031_sides(r)
                differ = self.periods_differ(one.content, two.content, period(one), period(two))
                (skipped if differ or self.f031_refuses({}, [one, two]) else rows).append(r)
            if len(rows) >= limit or len(page) < limit:
                break
            params["offset"] += limit
        else:
            cap_hit = True
        # Recorded after paging (a record written mid-loop would shift the OFFSET past unread pairs), in a
        # session of its own, so a failed write leaves the candidates as read.
        try:
            if skipped:
                async with self.db.session() as skip_session:
                    for r in skipped:
                        await self._emit_event(
                            skip_session,
                            "f031_period_skip",
                            {"key": r.period_key, "fact1_id": str(r.fact1_id), "fact2_id": str(r.fact2_id)},
                        )
                    await skip_session.commit()
        except Exception:
            logger.warning("F031: %d skip records not written, the pairs are read again", len(skipped), exc_info=True)
        logger.info(
            "F031 candidates (exact-day dates): pages=%d skipped=%d cap_hit=%s eligible=%d ms=%d",
            pages,
            len(skipped),
            cap_hit,
            len(rows),
            (time.monotonic() - started) * 1000,
        )
        return rows

    async def entity_key_vocabulary(self, limit: int = 50_000) -> frozenset[str]:
        """R3.3: distinct entity keys of ACTIVE facts for this agent (NER-lite
        vocab matching). Active join per the fact_entity_keys read invariant.

        codex P2: cached on this instance (TTL `_ENTITY_VOCAB_TTL_SECONDS`)
        and invalidated at both entity-row write sites (`_learn`,
        `_confirm_duplicate`) so a fact learned by THIS process is visible to
        the vocab immediately, not after the TTL elapses. The TTL still
        applies as a floor for entity keys written by a DIFFERENT process
        (e.g. the backfill script), which cannot invalidate this instance's
        cache.

        codex P2 round 3: the DB round-trip below has an `await`, so a write
        can land while this call is in flight. Snapshotting
        `self._entity_vocab_gen` before the round-trip and only STORING the
        result if it is unchanged afterward closes the "late store" race the
        round-2 dirty flag couldn't: a rebuild that STARTS before a write
        invalidates the cache but FINISHES after would otherwise clobber the
        (correctly cleared) cache with a now-stale result — the dirty flag
        only gates the write side's own re-invalidation, never a
        concurrently in-flight read's store. Race-free without a lock:
        asyncio is single-threaded/cooperative, so a writer can only
        interleave at the `await` inside the round-trip; the comparison and
        the store immediately after it are synchronous with no `await`
        between them, so nothing can interleave there either.
        """
        cached = self._entity_vocab_cache
        now = time.monotonic()
        if cached is not None and now - cached[1] < _ENTITY_VOCAB_TTL_SECONDS:
            return cached[0]
        gen = self._entity_vocab_gen
        async with self.db.session() as session:
            rows = await session.execute(
                text(
                    "SELECT DISTINCT ek.entity_key FROM heart.fact_entity_keys ek "
                    "JOIN heart.facts f ON f.id = ek.fact_id "
                    "WHERE ek.agent_id = :a AND f.active = true LIMIT :lim"
                ),
                {"a": self.agent_id, "lim": limit},
            )
            vocab = frozenset(r[0] for r in rows)
        if gen == self._entity_vocab_gen:
            self._entity_vocab_cache = (vocab, now)
        return vocab

    async def fetch_by_entity_keys(
        self,
        keys: list[str],
        limit: int = 8,
        *,
        track: bool = True,
        exclude_fact_ids: list[UUID] | set[UUID] | None = None,
        common_key_limit: int | None = None,
    ):
        """R3.3: active facts matching any entity key, ranked by matched-key
        count then recency/ordinal. MUST join facts on active=true (entity
        rows survive supersession).

        codex P2: also returns ``subject``/``event_date`` so
        ``_keyed_to_pipeline`` can populate the same metadata keys the normal
        fact-recall path does — otherwise keyed-only dated facts are invisible
        to the recency resolver's same-subject grouping.

        codex P2 round 6: also returns ``source_episode_id`` (cast to text,
        matching ``_attach_fact_source_episodes``'s convention exactly).
        That helper runs BEFORE the keyed leg's results are merged into
        ``run_recall_pipeline``'s output list, so it can never attach this
        field to a keyed hit — without it here, keyed facts silently fall
        into the formatter's "-- Other --" session bucket under
        session-grouped display.

        codex P2 round 10: tracks access (recall_count, last_recalled_at) for
        every returned row, awaited through ``track_access`` once the SELECT's
        session is closed (its lock order, its time budget) — retrieval ==
        access, mirroring ``search()``'s semantics. This is deliberately the OPPOSITE of
        ``find_similar_facts``'s dedup probe, which opts OUT of tracking
        (audit S9: a dedup probe never surfaces to a consumer, so tracking
        it inflates the counters for nothing). A keyed hit DOES surface —
        it's a real retrieval leg result — so without this, a fact found
        ONLY via its entity keys never accumulates recall signal, and
        ``_phase_stale_scan`` can deactivate a fact that is in active keyed
        use. Skipped when the result set is empty; failures are swallowed
        (mirrors ``track_access``) so a tracking hiccup never turns into a
        lost retrieval result for the caller.

        R3v2: ``track`` defaults True (unchanged default-path behavior). Round-2
        bulk candidate fetches pass ``track=False`` — only facts that survive to
        be surfaced to a consumer should accumulate recall signal; a bulk
        candidate pool that gets filtered down before surfacing is not itself a
        retrieval-leg result, mirroring the dedup-probe rationale above. Callers
        that need tracking for their own survivors call ``track_access``
        separately.

        R3v2 final review: ``ORDER BY`` ends in ``f.id`` as a total-order
        tie-break. ``learned_at`` is a server-default timestamp — on a
        bulk-backfilled corpus every row in a batch can share the identical
        transaction-constant value, so without a final deterministic column
        WHICH rows survive the ``LIMIT`` (round 1's 8, round 2's 256) is
        Postgres-unstable across runs. R3v2's key derivation and MAB's
        gate-1 re-simulation both lean on candidate-set determinism, so this
        also (deliberately) touches round 1's fetch — only previously-tied
        rows can reorder, so it is not a byte-identity violation (pinned by
        the existing ``recall_deep`` snapshot test).

        K-13: also returns ``source`` so the keyed builders can mark a fact
        the agent inferred or merged.

        codex r5: ``exclude_fact_ids`` pushes round-2's r1-exclusion into
        the SQL fetch itself, rather than relying solely on the Python-side
        filter downstream. Derived R2 keys often match the r1 facts' own
        entity rows (they seeded those keys in the first place), so
        without this, the capped ``LIMIT`` could fill with r1 rows
        guaranteed to be dropped by the caller's post-fetch filter right
        after — with a small cap, a fresh hop fact just beyond the LIMIT
        would never even be fetched. Round-1's own call site passes
        nothing, so its query is unchanged (no exclude clause appended).
        Binds the raw UUID list cast to ``uuid[]`` (mirrors
        ``entity_keys_for_facts``'s r4 fix) so the exclusion doesn't
        damage the index either.

        Recall quality B: with ``common_key_limit`` set, one grouped count gives
        each key's number of active facts for this agent (before exclusions).
        When at least one matched key is on at most that many facts and still has
        a fact outside ``exclude_fact_ids``, keys above it are left out of the
        fetch (before the LIMIT); a request whose keys are all common, or whose
        rare keys' facts are all excluded, keeps them. Rows rank by their rarest matched key, then
        matched-key count, then recency. None: the SQL above, unchanged.
        """
        if not keys:
            return []
        async with self.db.session() as session:
            params: dict = {"a": self.agent_id, "keys": keys, "lim": limit}
            exclude_clause = ""
            if exclude_fact_ids:
                exclude_clause = "  AND NOT (f.id = ANY(CAST(:exclude_ids AS uuid[]))) "
                params["exclude_ids"] = [str(i) for i in exclude_fact_ids]
            if common_key_limit is None:
                head, key_join, rarest, order = "", "", "", "ORDER BY matched DESC, "
            else:
                params["common"] = common_key_limit
                # eligible: the key's facts this call can still return
                eligible = (
                    "COUNT(*) FILTER (WHERE NOT (f.id = ANY(CAST(:exclude_ids AS uuid[]))))"
                    if exclude_fact_ids
                    else "COUNT(*)"
                )
                head = (
                    f"WITH kf AS (SELECT ek.entity_key, COUNT(*) AS n, {eligible} AS e "
                    "  FROM heart.fact_entity_keys ek JOIN heart.facts f ON f.id = ek.fact_id "
                    "  WHERE ek.agent_id = :a AND ek.entity_key = ANY(:keys) "
                    "    AND f.active = true AND f.agent_id = :a GROUP BY ek.entity_key), "
                    "used AS (SELECT entity_key, n FROM kf WHERE n <= :common "
                    "  OR NOT EXISTS (SELECT 1 FROM kf WHERE n <= :common AND e > 0)) "
                )
                key_join = "JOIN used u ON u.entity_key = ek.entity_key "
                rarest = ", MIN(u.n) AS rarest "
                order = "ORDER BY rarest, matched DESC, "
            rows = await session.execute(
                text(
                    head
                    + "SELECT f.id, f.content, f.learned_at, f.source_ordinal, "
                    "       f.subject, f.event_date, f.valid_from, f.valid_to, f.mentioned_at, "
                    "       f.source_episode_id::text AS source_episode_id, "
                    "       f.attribute_key, f.subject_key, f.source, "
                    "       COUNT(DISTINCT ek.entity_key) AS matched "
                    + rarest
                    + "FROM heart.fact_entity_keys ek "
                    "JOIN heart.facts f ON f.id = ek.fact_id "
                    + key_join
                    + "WHERE ek.agent_id = :a AND ek.entity_key = ANY(:keys) "
                    "  AND f.active = true AND f.agent_id = :a "
                    + exclude_clause
                    + "GROUP BY f.id, f.content, f.learned_at, f.source_ordinal, "
                    "         f.subject, f.event_date, f.valid_from, f.valid_to, f.mentioned_at, f.source_episode_id, "
                    "         f.attribute_key, f.subject_key, f.source "
                    + order
                    + "f.learned_at DESC, "
                    "         f.source_ordinal DESC NULLS LAST, f.id "
                    "LIMIT :lim"
                ),
                params,
            )
            result_rows = list(rows)
        if track and result_rows:
            await self.track_access([r.id for r in result_rows], _TRACK_ACCESS_AWAITED_RETRY_MS)
        return result_rows

    async def entity_keys_for_facts(self, fact_ids: list[UUID]) -> dict[UUID, list[str]]:
        """R3v2: the fact_entity_keys rows of the given facts, grouped by fact,
        keys sorted alphabetically (deterministic round-2 key derivation).
        Active-joined + agent-scoped per the F085 read invariant.

        codex r4: ``ek.fact_id = ANY(CAST(:ids AS uuid[]))`` casts the BOUND
        PARAMETER array to ``uuid[]``, not the column to text — the prior
        ``ek.fact_id::text = ANY(:ids)`` cast the (fact_id, entity_key) PK
        column itself, defeating its index and forcing a full scan of the
        agent's key rows per call. Mirrors the existing
        ``CAST(:ids AS uuid[])`` idiom used elsewhere in this codebase
        (retrieval_pipeline.py's adjacency-boost and fact-source-episode
        lookups) — same string-list binding, just the cast moved.
        """
        if not fact_ids:
            return {}
        async with self.db.session() as session:
            rows = await session.execute(
                text(
                    "SELECT ek.fact_id, ek.entity_key "
                    "FROM heart.fact_entity_keys ek "
                    "JOIN heart.facts f ON f.id = ek.fact_id "
                    "WHERE ek.agent_id = :a AND f.agent_id = :a AND f.active = true "
                    "  AND ek.fact_id = ANY(CAST(:ids AS uuid[])) "
                    "ORDER BY ek.fact_id, ek.entity_key"
                ),
                {"a": self.agent_id, "ids": [str(i) for i in fact_ids]},
            )
            out: dict[UUID, list[str]] = {}
            for r in rows:
                out.setdefault(r.fact_id, []).append(r.entity_key)
            return out

    async def fetch_exemplars_by_vector(
        self,
        query_embedding: list[float],
        limit: int = 25,
        *,
        exclude_fact_ids: list[UUID] | set[UUID] | None = None,
    ) -> list[ExemplarHit]:
        """F086: K nearest active exemplar facts by cosine (source-filtered).

        Same ANN-horizon margin as ``_find_similar_for_dedup`` — the partial
        HNSW index (migration 066) is scoped to ``source =
        'exemplar_extractor' AND active = true`` so this walk never touches the
        much larger general embedding index.

        Codex r8: ``exclude_fact_ids`` pushes the caller's F071 cross-context
        exclusion set into the LIMIT itself (mirrors ``fetch_by_entity_keys``'s
        idiom) so ids the assembly-time F071 filter will drop don't spend the K
        budget, starving fresh below-LIMIT examples. NOTE: this is the F071
        already-in-context set, NOT the Stage-1-surfaced exemplar ids — those
        are deliberately re-fetched (strip-and-refetch design).
        """
        vec_lit = "[" + ",".join(str(x) for x in query_embedding) + "]"
        params: dict = {"v": vec_lit, "agent_id": self.agent_id, "limit": limit}
        exclude_clause = ""
        if exclude_fact_ids:
            exclude_clause = "  AND NOT (id = ANY(CAST(:exclude_ids AS uuid[]))) "
            params["exclude_ids"] = [str(i) for i in exclude_fact_ids]
        async with self.db.session() as session:
            await set_local_ef_search(session, 100)
            rows = (
                await session.execute(
                    (await vector_slot(session, self.agent_id, query_embedding)).statement(
                        "SELECT id, content, "
                        "       1 - (@vector <=> CAST(:v AS vector)) AS similarity "
                        "FROM heart.facts "
                        "WHERE agent_id = :agent_id "
                        "  AND active = true "
                        "  AND source = 'exemplar_extractor' "
                        "  AND @vector IS NOT NULL " + exclude_clause + "ORDER BY @vector <=> CAST(:v AS vector) "
                        "LIMIT :limit"
                    ),
                    params,
                )
            ).fetchall()
        return [ExemplarHit(id=r.id, content=r.content, similarity=float(r.similarity)) for r in rows]

    async def exemplar_ids_among(self, fact_ids: list[UUID] | set[UUID]) -> set[UUID]:
        """F086 codex r15: the subset of ``fact_ids`` that are exemplar-source
        (agent-scoped). Stage 1.7's assembly uses this to drop STRAY exemplar
        rows -- exemplar-source facts that ordinary recall (BM25/hybrid, or below
        the leg's top-K/floor) surfaced UNTAGGED and that are NOT in the fetched
        hit set -- so once the dedicated examples block renders it is the sole
        exemplar surface. (Resurrected after r10 removed it; r10's fetched-set
        strip alone missed rows outside the fetched set.)
        """
        if not fact_ids:
            return set()
        async with self.db.session() as session:
            rows = await session.execute(
                text(
                    "SELECT id FROM heart.facts "
                    "WHERE agent_id = :a AND source = 'exemplar_extractor' "
                    "  AND id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"a": self.agent_id, "ids": [str(i) for i in fact_ids]},
            )
            return {r.id for r in rows}

    async def has_outside_reports(self) -> bool:
        """Whether there can be an ``outside_report`` fact of this agent. That there is none is kept for
        ``_EXEMPLAR_EXISTS_TTL_SECONDS``, until one is stored in this process."""
        now = time.monotonic()
        found_none = self._no_outside_reports_at
        if found_none is not None and now - found_none < _EXEMPLAR_EXISTS_TTL_SECONDS:
            return False
        stmt = select(Fact.id).where(Fact.agent_id == self.agent_id, Fact.source == OUTSIDE_REPORT_SOURCE).limit(1)
        async with self.db.session() as session:
            exists = (await session.execute(stmt)).first() is not None
        if not exists:
            self._no_outside_reports_at = now
        return exists

    async def has_exemplars(self) -> bool:
        """F086: cached existence probe for any active exemplar_extractor fact.

        Cached on this instance (TTL ``_EXEMPLAR_EXISTS_TTL_SECONDS``) and
        invalidated immediately after a same-process ``learn()`` call stores
        an exemplar fact (see the sibling branch in ``learn()``'s finally
        block, and ``_invalidate_exemplar_cache``) — same generation-counter
        race-closing shape as ``entity_key_vocabulary`` (see that method's
        docstring for why the gen snapshot-before-await is needed).
        """
        cached = self._exemplar_exists_cache
        now = time.monotonic()
        if cached is not None and now - cached[1] < _EXEMPLAR_EXISTS_TTL_SECONDS:
            return cached[0]
        gen = self._exemplar_exists_gen
        async with self.db.session() as session:
            result = await session.execute(
                text(
                    "SELECT EXISTS(SELECT 1 FROM heart.facts WHERE agent_id = :a "
                    "AND source = 'exemplar_extractor' AND active = true)"
                ),
                {"a": self.agent_id},
            )
            exists = bool(result.scalar())
        if gen == self._exemplar_exists_gen:
            self._exemplar_exists_cache = (exists, now)
        return exists

    # Persisted FactSummary fields that only the primary Heart leg carries in
    # RecallResult.metadata. The keyed, keyed_r2, exemplar and graph-expansion
    # legs each build their own metadata dict from their own narrower SELECT, so
    # a fact found by one of those reaches a consumer without them. All four
    # legs are ENABLED in prod, so this is a live divergence, not a latent one.
    #
    # DERIVED from FactSummary, like `tools._LEGACY_FACT_KEYS`. The first version
    # was a hand-written tuple and immediately drifted from its sibling — it
    # omitted `event_date`, so a dated fact arriving via the exemplar or graph
    # leg was backfilled with None and silently misclassified by any script
    # filtering on date. Two hand-maintained lists claiming to mirror one model
    # is the same failure twice.
    #
    # Excluded: `id`/`content` (the caller already has them), `score`
    # (search-time, not persisted), and `recency_status`/`recency_date`
    # (transient verdicts the recency resolver writes downstream — absent there
    # genuinely means "no verdict"). `test_legacy_summary_fields_are_columns`
    # asserts every remaining name is a real `Fact` column, so a FactSummary
    # field that is NOT persisted fails a test instead of a SELECT at runtime.
    # (the exclusion set lives at module level — a genexpr in a class body
    # cannot see sibling class attributes)
    LEGACY_SUMMARY_FIELDS: tuple[str, ...] = tuple(
        f for f in FactSummary.model_fields if f not in _NOT_PERSISTED_FACT_FIELDS
    )

    async def fetch_legacy_fields(
        self,
        fact_ids: Sequence[UUID],
        session: AsyncSession | None = None,
    ) -> dict[UUID, dict[str, Any]]:
        """One SELECT returning ``LEGACY_SUMMARY_FIELDS`` per id.

        Keyed off which fields a row is MISSING rather than off which leg
        produced it, so a leg added later is covered without touching this —
        the per-leg alternative is four metadata dicts that have to be kept in
        step, which is precisely the shape that drifted three times in one
        review cycle.
        """
        if not fact_ids:
            return {}
        if session is None:
            async with self.db.session() as session:
                return await self._fetch_legacy_fields(fact_ids, session)
        return await self._fetch_legacy_fields(fact_ids, session)

    async def _fetch_legacy_fields(
        self,
        fact_ids: Sequence[UUID],
        session: AsyncSession,
    ) -> dict[UUID, dict[str, Any]]:
        cols = [getattr(Fact, f) for f in self.LEGACY_SUMMARY_FIELDS]
        result = await session.execute(select(Fact.id, *cols).where(Fact.id.in_(list(fact_ids))))
        out: dict[UUID, dict[str, Any]] = {}
        for row in result.all():
            vals = dict(zip(self.LEGACY_SUMMARY_FIELDS, row[1:], strict=True))
            # `tags` is a nullable ARRAY; normalise NULL to [] so a consumer can
            # iterate without a None check, and copy so rows never share a list.
            # Apply the SAME null-normalisations `_to_summary` applies when it
            # builds a FactSummary, or the identical fact reads differently
            # depending on which leg found it — which is the whole defect this
            # backfill exists to close. Migration 064 leaves `overrides_prior`
            # NULL on existing rows and non-override facts are stored NULL, so
            # this is the common case, not an edge one.
            #
            # Mirrored EXACTLY, including confidence: NULL reads as 1.0 and a
            # genuine 0.0 stays 0.0, as in the primary path. Change both
            # together, or the same fact reads differently by leg.
            vals["tags"] = list(vals["tags"] or [])
            vals["confidence"] = 1.0 if vals["confidence"] is None else vals["confidence"]
            vals["active"] = vals["active"] if vals["active"] is not None else True
            vals["overrides_prior"] = bool(vals["overrides_prior"] or False)
            # Match the primary leg's TYPE, not just its presence:
            # `Heart._to_recall_result` emits `event_date` as an isoformat
            # string, so returning a `date` here would make the same field a
            # different type depending on which leg found the fact — a subtler
            # version of the bug this backfill exists to fix.
            for key in ("event_date", "valid_from", "valid_to", "mentioned_at"):
                if vals.get(key) is not None:
                    vals[key] = vals[key].isoformat()
            out[row[0]] = vals
        return out
