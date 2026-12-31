"""Pure retrieval pipeline extracted from `recall_deep` (F051 Phase 1).

This module owns the full recall orchestration that used to live inside
``nous.api.tools.recall_deep``:

- Heart memory search (episodes, facts, procedures, censors)
- F022 Phase 2 cross-type graph expansion (Heart results -> decision neighbors)
- Brain decision query
- F022 graph expansion with 1-hop fallback
- F022 Phase 4 spreading activation (density-gated, CTE-based multi-hop)
- F022 Phase 3 contradiction detection (GraphEdge 'contradicts' scan)

The function returns structured ``PipelineResult`` objects + ``PipelineStats``
so callers can either:

- Format them for display (``nous.api.tools.recall_deep`` -> LLM tool output)
- Score them against qrels (``nous_eval.retrieval_runner`` -> F051 harness)

Byte-identical text output is a hard invariant of the refactor; see
``tests/fixtures/recall_deep_text_snapshot.txt`` + the matching snapshot test.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import time
import weakref
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from sqlalchemy import select

from nous.brain.decision_basis import basis_warning, changes_for, format_changes
from nous.brain.embeddings import embed_query
from nous.brain.graph_constants import is_associative
from nous.brain.vector_slot import slot as vector_slot
from nous.heart.exemplars import parse_label
from nous.heart.facts import _TRACK_ACCESS_AWAITED_RETRY_MS
from nous.heart.keys import extract_entity_candidates, normalize_key
from nous.heart.schemas import always_marked
from nous.heart.search import (
    VECTOR_LEG_EF_SEARCH,
    VECTOR_LEG_MAX_SCAN_TUPLES,
    set_local_ef_search,
    summarize_keyword_stats,
    with_keyword_stats,
)
from nous.heart.temporal import Interval, as_date, interval_relation
from nous.observability.retrieval_trace import (
    BELOW_FLOOR,
    BUDGET_TRUNCATED,
    DEDUPED,
    F071_EXCLUDED,
    FILTER_DROPPED,
    NULL_TRACE,
    REPLACED_AT_MERGE,
    SLICED_OFF,
    SUPERSEDED,
    TYPE_EXCLUDED,
    UNACCOUNTED,
)
from nous.utils import note_stage_error

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from nous.brain.brain import Brain
    from nous.brain.schemas import DecisionSummary, NeighborResult
    from nous.config import Settings
    from nous.heart.facts import ExemplarHit
    from nous.heart.heart import Heart
    from nous.heart.schemas import RecallResult

logger = logging.getLogger(__name__)

# C1: which disposition each `hybrid_search` discard stage maps to. The stage
# strings are produced in `nous/heart/search.py`; `_CHUNK_DROP_STAGES` is
# asserted against them by test so a stage added there without an entry here
# is caught at build rather than absorbed at runtime.
#
# Read via `.get(..., UNACCOUNTED)`, never `[]`: the drain sits in the
# retrieval hot path outside any try/except, and a KeyError there would kill
# the whole recall for a telemetry gap — inverting F091's own rule that
# telemetry must never break the thing it observes. UNACCOUNTED is the honest
# fallback: it means precisely "no site claimed this", which is true.
_CHUNK_DROP_DISPOSITIONS = {
    "rrf_merge": SLICED_OFF,
    "keyword_only_limit": SLICED_OFF,
    "keyword_filter": FILTER_DROPPED,
    "keyword_filter_limit": SLICED_OFF,
}

# F086: memory-referential interrogatives are NOT classification-shaped.
# Deliberately narrow — trec-style classification queries ARE questions and
# must trigger. Codex r2: the ambiguous prefixes (`did i/we/you`, `what did`,
# `what have i/we`) over-matched ordinary banking77 classification shapes like
# "did I get charged twice" / "did I make a cash withdrawal", silencing the leg
# on a class the feature targets. They now require an actual stored-memory verb
# (say/tell/mention/ask/discuss/talk about/give/share) within a few words, so a
# bare past-tense question is left classification-shaped.
# Codex r18: `have i/we/you` joins the memory-verb-gated prefixes ("Have I told
# you my card PIN?" is a memory recall, not a classification utterance), and
# `remember`/`recall` join the standalone memory-referential words. A bare
# `\bremember\b` / `\brecall\b` block is defensible across the 5 MAB sources:
# trec asks what/who/where, banking77/clinic150/nlu are imperative/declarative
# ("transfer $50", "set an alarm") — none plausibly OPEN a classification
# utterance with "remember"/"recall", which are inherently about stored history.
# The standalone phrases (remind me, last time, earlier, ...) match on their own.
_MEMORY_VERB = (
    r"(?:say|said|tell|told|mention(?:ed)?|ask(?:ed)?|discuss(?:ed)?"
    r"|talk(?:ed)?\s+about|give(?:n)?|gave|shar(?:e|ed))"
)
_MEMORY_REFERENTIAL = re.compile(
    r"\b(?:"
    r"(?:did\s+(?:i|we|you)|have\s+(?:i|we|you)|what\s+did|what\s+have\s+(?:i|we))(?:\s+\w+){0,4}?\s+"
    + _MEMORY_VERB
    + r"|remind me|last time|earlier|previous(?:ly)?|remember|recall"
    r"|we (?:discussed|talked)|you (?:said|told|mentioned)"
    r")\b",
    re.IGNORECASE,
)


def _is_classification_shaped(query: str, max_words: int) -> bool:
    words = query.split()
    return 0 < len(words) <= max_words and not _MEMORY_REFERENTIAL.search(query)


# Spreading-activation result window: at most this many activated nodes are
# appended per recall (the CTE's historic LIMIT). The CTE is over-fetched at
# 2x so rows dropped by content resolution (inactive/foreign/dangling —
# codex P2 round 5, PR #555) backfill from lower-ranked valid nodes instead
# of consuming the window.
_SPREADING_RESULT_CAP = 20
_SPREADING_OVERFETCH_LIMIT = 40

# Spreading-activation density gate: TTL cache per Brain instance.
# Density only moves at sleep-cycle cadence (densifier/pruning), so paying
# the graph_edges aggregate on EVERY recall with decision hits is pure
# overhead now that prod density sits above the auto-mode threshold.
# WeakKeyDictionary so a torn-down Brain frees its entry.
_DENSITY_GATE_TTL_SECONDS = 300.0
_density_gate_cache: "weakref.WeakKeyDictionary[object, tuple[float, float]]" = (
    weakref.WeakKeyDictionary()
)

# ---------------------------------------------------------------------------
# Structured result types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PipelineResult:
    """Structured result from the full recall pipeline.

    Unlike the text output of ``recall_deep``, this is machine-consumable.
    Callers can format it for LLM display OR score it against qrels.

    ``metadata`` carries type-specific fields the formatter needs to
    reconstruct the legacy text output without re-querying:
    decisions surface ``category``, ``stakes``, ``confidence``.
    """

    id: UUID
    type: Literal["episode", "fact", "procedure", "censor", "decision", "chunk"]
    description: str
    score: float
    source: Literal[
        "heart", "brain", "graph_expanded", "spreading_activation"
    ] = "heart"
    edge_relation: str | None = None
    contradicts: list[UUID] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class PipelineStats:
    """Metadata about which stages fired, for report diagnostics."""

    ce_reranked: bool = False
    mmr_applied: bool = False
    graph_expansion_used: bool = False
    spreading_activation_used: bool = False
    contradiction_checks_ran: bool = False
    # F067 observability: True iff the chunk-recall stage was eligible
    # AND attempted. Mirrors ``_PipelineAccumulator.chunks_searched`` —
    # surfaced here so callers (recall_deep logger, eval harness) can
    # distinguish "feature flag off / ineligible memory_types" from
    # "stage ran but produced 0 chunks in top-K".
    chunks_searched: bool = False
    n_heart_results: int = 0
    n_brain_results: int = 0
    n_graph_expanded: int = 0
    # Per-stage error counts surfaced to eval reports. Keys are pipeline
    # stage names: "heart_recall", "brain", "heart_graph_neighbors",
    # "decision_neighbors", "spreading_activation", "contradiction_query".
    # N1 (2026-08-02): Heart's INTERNAL per-sub-search exceptions are now
    # included too, under "heart_recall_<type>" (e.g. "heart_recall_fact") —
    # the pipeline passes ``acc.stage_errors`` into ``Heart.recall``, which
    # increments a key per failed leg. Previously those were caught and
    # logged at WARN inside Heart with nothing reaching the caller, so a
    # crashed fact leg was indistinguishable from an empty one.
    n_stage_errors: dict[str, int] = field(default_factory=dict)
    # The first error text per ``n_stage_errors`` key ("Class: first line").
    # ``failure_note`` turns the two into the line recall_deep shows the model.
    stage_error_msgs: dict[str, str] = field(default_factory=dict)
    # Raw contradiction edges (source_id, source_type, target_id, target_type).
    # Preserves byte-identical warning emission for the legacy formatter
    # because PipelineResult.contradicts deduplicates and loses source-type
    # information.
    contradiction_edges: list[tuple[UUID, str, UUID, str]] = field(
        default_factory=list
    )
    # F071: count of results dropped because their id was in the current turn's
    # system prompt (cross-context dedup). 0 when feature flag is off / no
    # exclusion set was passed. Surfaced in recall_deep INFO log so the
    # duplication-tax measurement is grep-able from prod.
    excluded_in_context: int = 0
    # Results dropped because they are the calling conversation itself (its
    # ongoing episode or a dialogue chunk of it, see own_session_exclusions).
    excluded_own_session: int = 0
    # N7 follow-up: legs this call ATTEMPTED, marked at each stage's entry
    # before its work ran — so a leg that executed and produced nothing is
    # still named. Lets a consumer distinguish "this leg was never run" from
    # "it ran and returned nothing" — which no set of config flags can
    # answer, since the one-hop fallback is skipped when spreading succeeds
    # and that is decided at runtime.
    attempted_legs: frozenset[str] = frozenset()
    # F080: True iff coherent ranking was active for this call (censors +
    # procedures excluded from the ranked pool). Observability only — not
    # formatted into recall_deep text, so it does not affect the snapshot.
    coherent_ranking_applied: bool = False
    # R3.3 (F085): True iff the keyed fact leg was flag-enabled AND the query
    # yielded at least one entity candidate (regardless of whether any row
    # was actually found — mirrors chunks_searched's "eligible AND attempted"
    # semantics).
    keyed_leg_used: bool = False
    # Count of keyed PipelineResults merged at assembly time (after id-dedup
    # against every other leg, BEFORE the F071 exclude_ids filter — a keyed
    # hit dropped by exclude_ids still counts here; stats-only drift).
    n_keyed: int = 0
    # Count of keyed candidates dropped because their id already existed in
    # the result set from another leg (corroboration, not a new find).
    n_keyed_dup: int = 0
    # R3v2: count of round-2 keyed PipelineResults merged at assembly time
    # (same accounting convention as n_keyed above).
    n_keyed_r2: int = 0
    # R3v2: count of round-2 keyed candidates dropped because their id
    # already existed in the result set from another leg (same accounting
    # convention as n_keyed_dup above). codex r3: computed primarily by the
    # assembly-time filter against the FULL cross-leg existing_ids set
    # (before the K2 slice — a candidate already surfaced elsewhere must
    # never consume a K2 slot only to be dropped), plus any residual
    # dedup from _keyed_r2_to_pipeline's own redundant-belt check. codex
    # r4: also includes candidates dropped by the same pre-slice filter
    # for being F071-excluded (already in the current turn's context).
    n_keyed_r2_dup: int = 0
    # R3v2: True iff round 2 ran and EITHER the key-derivation cap or the
    # candidate-fetch cap was hit (possibly-truncated -- reaching exactly
    # the candidate LIMIT is indistinguishable from "there were more").
    keyed_r2_truncated: bool = False
    # F086: True iff the exemplar leg was flag-enabled, query was
    # classification-shaped, AND the store existence-probe returned True
    # (mirrors keyed_leg_used's "eligible AND attempted" semantics).
    exemplar_leg_used: bool = False
    # F086: count of exemplar PipelineResults merged at assembly time (after
    # id-dedup against every other leg). Same accounting convention as
    # n_keyed above.
    n_exemplar: int = 0
    # F086: count of exemplar candidates dropped because their id already
    # existed in the result set from another leg.
    n_exemplar_dup: int = 0


# ---------------------------------------------------------------------------
# Internal accumulator (mutable during the pipeline; frozen stats are emitted at end)
# ---------------------------------------------------------------------------


@dataclass
class _PipelineAccumulator:
    """Mutable staging area for a single pipeline run.

    We build up groups of results keyed by stage because the current text
    formatter needs to emit them in stage order (Heart section, Graph-Connected
    Decisions section, Brain Decisions section). Returning a flat list plus
    stats is enough for the eval harness; the formatter re-groups via
    ``source``.
    """

    # Stage 1: Heart recall results (raw RecallResult objects preserved for fidelity)
    heart_results: list["RecallResult"] = field(default_factory=list)
    heart_types_searched: list[str] = field(default_factory=list)

    # Stage 2: cross-type graph neighbors from Heart seeds (F022 Phase 2)
    heart_graph_decisions: list["NeighborResult"] = field(default_factory=list)
    # Recall quality B: linked decisions below the hard cutoff; Stage 4 must not bring them back.
    linked_decisions_dropped: set[UUID] = field(default_factory=set)
    # Stage 2b: non-decision graph neighbors from Heart/chunk seeds.
    # Path A (heart_graph_all_types_enabled): when set, this collects
    # fact/episode/chunk/procedure neighbors that previously had no consumer.
    # Kept distinct from heart_graph_decisions so the existing
    # decision-focused stage's downstream formatter/scorer shape is
    # unchanged when the flag is off.
    heart_graph_memory_neighbors: list["NeighborResult"] = field(default_factory=list)

    # Stage 3: Brain decision results
    decision_results: list["DecisionSummary"] = field(default_factory=list)

    # Stage 4: graph-expanded decisions (1-hop neighbors OR spreading activation)
    graph_expanded: list["NeighborResult"] = field(default_factory=list)

    # Stage 5: contradiction edges (source_id, source_type, target_id, target_type)
    contradictions: list[tuple[UUID, str, UUID, str]] = field(default_factory=list)

    # F067 Stage 1.5: chunk-recall results
    # Shape: (id, content, score, episode_id) — see _search_episode_chunks.
    chunk_results: list[tuple[UUID, str, float, UUID]] = field(default_factory=list)

    # C1/F091: the chunk leg's in-memory discard set, shape
    # (id, vector_rank|None, keyword_rank|None, best_leg_score|None, stage).
    #
    # BUFFERED here rather than registered at Stage 1.5, because
    # ``RetrievalTrace.add`` is first-wins against a SHARED ``max_candidates``
    # budget. This is the largest population on the path (up to
    # ``2 * limit_expanded - limit``, ~150 at the live config), so registering
    # it at the stage would consume the budget ahead of keyed / keyed_r2 /
    # exemplar / brain / graph_expanded and strip THEIR candidate detail. The
    # drain runs at assembly, after every other leg has claimed its slots —
    # losers last, globally, not just within this leg.
    chunk_dropped: list = field(default_factory=list)

    # A4: the chunk leg's per-call keyword records (one per ``hybrid_search``
    # call). Same lifetime rules as ``chunk_dropped``: filled while the helper
    # runs, folded into the leg at assembly, cleared if the leg's content fetch
    # raises.
    chunk_keyword_stats: list = field(default_factory=list)

    # R3.3 Stage 1.6: keyed fact-leg rows (raw SQLAlchemy Row objects from
    # FactManager.fetch_by_entity_keys — id, content, learned_at,
    # source_ordinal, matched).
    keyed_results: list = field(default_factory=list)
    keyed_leg_used: bool = False
    # Set during assembly in run_recall_pipeline (after existing_ids from
    # every other leg is known) — not populated inside _run_stages.
    n_keyed_dup: int = 0

    # R3v2: round-2 keyed fact-leg rows (same Row shape as keyed_results),
    # FULLY RANKED by _rank_r2_candidates but NOT yet sliced to K2 (codex
    # r3: K2 selection moves to assembly time, after existing_ids is
    # complete across every leg — see run_recall_pipeline). Populated
    # inside _run_stages when keyed_fact_leg_rounds >= 2 and round 1
    # produced at least one hit.
    keyed_r2_results: list = field(default_factory=list)
    keyed_r2_truncated: bool = False
    # codex r3: True iff round 2 was attempted (mirrors chunks_searched's
    # "eligible AND attempted" semantics) — consumed at assembly time to
    # gate the combined keyed_r2 telemetry log line (re-added: this field
    # was removed as dead state by the final review's Minor 3 before the
    # telemetry line moved to assembly and needed a "did round 2 run" gate
    # again).
    keyed_r2_ran: bool = False
    # codex r3: stage-time counters threaded through to assembly so the
    # single combined telemetry log line there can report them alongside
    # the assembly-time selection count.
    keyed_r2_keys_examined: int = 0
    # codex r5: fetched candidate count. Now r1-FREE by construction —
    # fetch_by_entity_keys excludes r1 ids in the SQL itself (exclude_fact_ids),
    # so this no longer describes a "pre-r1-filter" fan-out count (it did
    # before r5); the Python-side r1_id_set filter downstream is belt-and-
    # suspenders and expected to drop 0 rows.
    keyed_r2_candidates: int = 0
    # Set during assembly (mirrors n_keyed_dup above) — not populated
    # inside _run_stages.
    n_keyed_r2_dup: int = 0

    # F086: Stage 1.7 exemplar-leg hits — ExemplarHit rows already filtered
    # by the similarity floor. Set during assembly's own n_exemplar_dup
    # accounting (mirrors keyed_results above).
    exemplar_hits: list = field(default_factory=list)
    exemplar_leg_used: bool = False

    # Flags
    searched_heart: bool = False
    coherent_ranking_applied: bool = False  # F080: filter actually ran this call
    spreading_activation_used: bool = False
    graph_expansion_used: bool = False
    contradiction_checks_ran: bool = False
    chunks_searched: bool = False

    # F105 Task 8: node id -> spreading activation of the existing candidates
    # Stage 4's CTE reached (no seeds). Empty unless the rescore flag is on and
    # spreading stayed the mechanism; consumed by _apply_spreading_rescore.
    spreading_rescore: dict[UUID, float] = field(default_factory=dict)

    # Per-stage error counter — incremented when a try/except around a stage
    # call catches an exception. Surfaced via PipelineStats.n_stage_errors.
    stage_errors: dict[str, int] = field(default_factory=dict)
    # Parallel to ``stage_errors``: the first failure's text per key (class and
    # first message line, see ``nous.utils.short_error``). It goes into the
    # trace leg's ``error`` beside the count, so the leg says what failed.
    stage_error_msgs: dict[str, str] = field(default_factory=dict)

    # N7 follow-up: legs this call ATTEMPTED, marked at each stage's entry
    # BEFORE its work runs — so a leg that ran and produced nothing is still
    # named. Consumers (the eval harness) previously re-derived this from
    # config flags, which cannot be correct: whether the one-hop fallback
    # runs depends on whether spreading succeeded at RUNTIME, and no
    # combination of flags predicts that. The producer reports it instead.
    attempted_legs: set[str] = field(default_factory=set)


# ---------------------------------------------------------------------------
# Failure note: the model-visible side of ``stage_errors``
# ---------------------------------------------------------------------------

# Stage-error keys left out of the note: the returned results are as complete
# as without the failure, because the step only chooses a mechanism, refines
# ranking or does bookkeeping, or the search falls back to the original query.
_NOTE_EXEMPT_STAGE_ERRORS = frozenset(
    {
        "spreading_density_check",  # chooses spreading vs 1-hop; 1-hop runs instead
        "spreading_query_gate",  # rows stay ungated, none lost
        "path_a_associative_gate",  # batch stays ungated, none lost
        "adjacency_boost",  # ranking refinement only
        "recall_reactivation",  # write-side bookkeeping, after results are final
        "fact_source_episodes",  # formatter session grouping only
        "exemplar_strip",  # stray exemplar rows stay in the results
        "decision_grouping",  # every decision still renders, ungrouped
        "source_rules",  # passages render unlabelled and undated, none lost
        "linked_decision_gate",  # linked decisions stay ungated, none lost
        "query_expansion",  # the original query is still searched
        "query_expansion_embed_fallback",  # same: the single-query path runs
        "merge_history",  # merged facts render without their sources, as with the flag off
        "fact_sources",  # graph-reached facts render without a marker, as with the flag off
    }
)

_NOTE_LABELS = {
    "brain": "decision search",
    "chunk_recall": "episode chunk search",
    "keyed": "keyed fact lookup",
    "keyed_r2": "keyed fact lookup",
    "exemplar": "example search",
    "heart_graph_neighbors": "graph expansion",
    "heart_graph_memory_neighbors": "graph expansion",
    "decision_neighbors": "graph expansion",
    "spreading_activation": "graph expansion",
    "contradiction_query": "contradiction check",
    "date_window": "date-window search",
}

# The note's verb when it is not "failed". The date-window leg never fails on
# its own: the search runs without it when the parse raises or the base embed
# fails ("skipped (embedding unavailable)": facts._search gives that cause).
_NOTE_VERBS = {"date_window": "skipped"}


def failure_note(stats: PipelineStats) -> str | None:
    """One line telling the model which legs failed, or None when none did.

    The trace goes to ``retrieval_log``, which the agent never reads, so without
    this a partly failed recall reads as a complete one with fewer hits. Skips
    ``*_duplicates`` (dedup counts, not errors) and ``_NOTE_EXEMPT_STAGE_ERRORS``.
    A key with no label (a future stage) is named as it is, not dropped.
    """
    errors = getattr(stats, "n_stage_errors", None) or {}
    msgs = getattr(stats, "stage_error_msgs", None) or {}
    failed: dict[str, str] = {}  # label -> part; one part per label, first wins
    keyword_only: dict[str, str] = {}
    for key in errors:
        if key.endswith("_duplicates") or key in _NOTE_EXEMPT_STAGE_ERRORS:
            continue
        if key.endswith("_embed_fallback"):
            # Same label as the leg's own failure key, so the two can be matched.
            base = key.removesuffix("_embed_fallback")
            label = "episode chunk search" if base == "chunk" else f"{base} search"
            keyword_only.setdefault(label, f"{label} used keyword-only (embedding unavailable)")
            continue
        label = _NOTE_LABELS.get(key) or (
            f"{key.removeprefix('heart_recall_')} search" if key.startswith("heart_recall_") else key
        )
        # The text's first field: the exception class, or the cause a skip was given.
        cause = msgs.get(key, "").split(":", 1)[0]
        verb = _NOTE_VERBS.get(key, "failed")
        failed.setdefault(label, f"{label} {verb} ({cause})" if cause else f"{label} {verb}")
    # A search that failed outright says so; its keyword-only fallback is moot.
    parts = list(failed.values()) + [p for label, p in keyword_only.items() if label not in failed]
    if not parts:
        return None
    return f"Note: {'; '.join(parts)}; results may be incomplete."


def disabled_legs(settings: "Settings") -> frozenset[str]:
    """``recall_deep_disabled_legs`` as a set; empty for a settings stand-in without it."""
    v = getattr(settings, "recall_deep_disabled_legs", None)
    return frozenset(v) if isinstance(v, (list, tuple, set, frozenset)) else frozenset()


# The recall_deep text's sections and the scope that shows each. One rule for
# the formatter (``tools._format_pipeline_text``) and for recall_deep_max_items,
# so a row the text will not show never takes one of its slots.
def text_section(r: PipelineResult) -> str | None:
    """The section of the recall_deep text ``r`` renders in, before scope:
    ``examples`` (an exemplar-leg row), ``heart`` (Heart Memory),
    ``graph_decisions`` (Graph-Connected Decisions), ``brain`` and
    ``brain_graph`` (Brain Decisions' search hits and graph rows), or None for
    a row no section shows."""
    meta = r.metadata
    if meta.get("retrieval_leg") == "exemplar":
        return "examples"
    if r.source == "heart" or meta.get("stage_origin") == "heart_graph_memory":
        return "heart"
    if r.source == "graph_expanded" and r.type == "decision" and meta.get("stage_origin") == "heart_graph":
        return "graph_decisions"
    if r.source == "brain":
        return "brain"
    if r.source in ("graph_expanded", "spreading_activation") and meta.get("stage_origin") == "brain_graph":
        return "brain_graph"
    return None


def section_shown(section: str | None, search_types: list[str]) -> bool:
    """Whether the recall_deep text shows ``section`` on a call scoped to ``search_types``."""
    search_all = "all" in search_types
    if section == "heart":
        return search_all or any(t in search_types for t in ("episode", "fact", "procedure", "censor"))
    if section in ("brain", "brain_graph"):
        return search_all or "decision" in search_types
    return section in ("graph_decisions", "examples")


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


async def own_session_exclusions(heart: "Heart", session_id: str | None) -> dict[str, set[str]] | None:
    """The calling conversation's own rows, for ``run_recall_pipeline(own_session=...)``.

    Its ongoing episodes (``active``: ``_end`` clears it, so an ended episode of a
    reused session id is a past conversation, out of the model's context, and stays
    recallable) and their dialogue chunks. Not their document chunks: an attachment
    or ``ingest_document`` is stored on the episode so the model can search the
    document, and after compaction recall is the only way back to its text. Not the
    session's facts either: they are what the conversation taught, and F071 already
    drops the ones in this turn's prompt. Agent-scoped. None when there is nothing.
    """
    if not session_id:
        return None
    from sqlalchemy import text as sa_text

    async with heart.db.session() as s:
        rows = (
            await s.execute(
                sa_text(
                    "SELECT 'episode', e.id::text FROM heart.episodes e "
                    "WHERE e.agent_id = :a AND e.session_id = :s AND e.active = true "
                    "UNION ALL "
                    "SELECT 'chunk', c.id::text FROM heart.episode_chunks c "
                    "JOIN heart.episodes e ON e.id = c.episode_id "
                    "WHERE e.agent_id = :a AND e.session_id = :s AND e.active = true "
                    "AND c.agent_id = :a AND c.source_kind = 'dialogue'"
                ),
                {"a": heart.agent_id, "s": session_id},
            )
        ).all()
    if not rows:
        return None
    out: dict[str, set[str]] = {"episode": set(), "chunk": set()}
    for kind, row_id in rows:
        out[kind].add(row_id)
    return out


async def run_recall_pipeline(
    query: str,
    heart: "Heart",
    brain: "Brain",
    settings: "Settings",
    limit: int = 10,
    memory_types: list[str] | None = None,
    residual_activations: dict[UUID, float] | None = None,
    apply_mmr: bool | None = None,
    rerank_by_score: bool = False,
    exclude_ids: dict[str, set[str]] | None = None,
    trace: object | None = None,
    own_session: dict[str, set[str]] | None = None,
) -> tuple[list[PipelineResult], PipelineStats]:
    """Run the full retrieval pipeline.

    This is what the production ``recall_deep`` tool runs, but returning
    structured results instead of formatted text.

    Args:
        query: Search query string.
        heart: Heart instance (owns episodes/facts/procedures/censors).
        brain: Brain instance (owns decisions + graph edges).
        settings: Settings controlling the feature flags
            (``graph_recall_enabled``, ``cross_type_linking_enabled``,
            ``spreading_activation_enabled``, ``contradiction_detection``,
            ``graph_recall_decay``, ``graph_recall_max_expand``,
            ``graph_recall_max_neighbors``).
        limit: Max results per sub-search.
        memory_types: Types to search (``episode, fact, procedure, censor,
            decision``). ``None`` or containing ``"all"`` searches everything.
        apply_mmr: F030.2 per-consumer MMR override. None=settings-driven,
            True=force MMR (bypass skip_after_ce), False=force MMR off.
        trace: F091 write-only telemetry collector. Defaults to the shared
            no-op, so behavior is byte-identical when telemetry is off — the
            pipeline only ever writes INTO it, never reads back out, so no
            branch can depend on trace state.
        own_session: the calling conversation's rows, ``{"episode": ids,
            "chunk": ids}`` from ``own_session_exclusions``; they are left out
            of the results. None excludes nothing.

    Returns:
        ``(results, stats)`` where ``results`` is a flat list of
        ``PipelineResult`` ordered by stage (heart -> heart_graph ->
        decisions -> graph_expanded), and ``stats`` exposes which stages
        fired. Contradiction edges are surfaced via ``stats.contradiction_checks_ran``
        plus the per-result ``contradicts`` field.
    """
    # F075 L3: parse the date window once per query when the leg is enabled.
    # The parser fails open on its own LLM errors (returns None); anything that
    # still escapes it is caught below, so None → no leg → byte-identical to today.
    tr = trace if trace is not None else NULL_TRACE
    _t0 = time.monotonic()
    date_window = None
    date_exc: Exception | None = None
    parser = getattr(heart, "date_window_parser", None)
    # Only the fact leg consumes the window, so skip the Haiku parse (latency +
    # budget) when facts aren't in scope, e.g. memory_types=["decision"] (codex P2).
    # `not memory_types` covers None AND [] — both default to "all" in _run_stages
    # (`memory_types or ["all"]`), so facts are searched and the parse must run.
    _facts_in_scope = not memory_types or "all" in memory_types or "fact" in memory_types
    if getattr(settings, "date_leg_enabled", False) and parser is not None and _facts_in_scope:
        import datetime as _dt

        try:
            date_window = await parser.parse(query, _dt.date.today())
        except Exception as exc:
            # Without the guard this aborted the retrieval. Counted once the
            # accumulator exists, just below.
            logger.warning("date-window parse raised; searching without a date window", exc_info=True)
            date_exc = exc

    acc = await _run_stages(
        query, heart, brain, settings, limit, memory_types,
        residual_activations, apply_mmr=apply_mmr, date_window=date_window,
        exclude_ids=exclude_ids, trace=tr,
    )
    if date_exc is not None:
        note_stage_error(acc.stage_errors, acc.stage_error_msgs, "date_window", date_exc)

    # Build flat PipelineResult list in stage order
    results: list[PipelineResult] = []
    disabled = disabled_legs(settings)

    def _tr_entries(leg: str, start: int) -> None:
        """F091: register everything appended since ``start`` under ``leg``."""
        for offset, r in enumerate(results[start:]):
            tr.add(r.id, r.type, leg, score=r.score, rank=offset + 1,
                   content=r.description)

    # recall_deep_disabled_legs: the rows of a disabled leg that still ran,
    # recorded dropped at the end (see the drain before finalize).
    disabled_rows: dict[str, list[PipelineResult]] = {}

    def _merge_leg(leg: str, rows: list[PipelineResult]) -> None:
        """Append one leg's rows, registered under ``leg``. A leg in
        recall_deep_disabled_legs still ran if its stage did (it seeds the
        graph legs), but its rows are left out here, so they take no slot.
        ``attempted`` and ``n_returned`` stay the stage's own answer (set by
        the loop below)."""
        if leg in disabled:
            tr.leg(leg, attempted=False, skip_reason="disabled")
            disabled_rows[leg] = rows
            return
        start = len(results)
        results.extend(rows)
        _tr_entries(leg, start)

    _merge_leg("heart_primary", _heart_results_to_pipeline(acc.heart_results))
    # F067: episode chunks appended to Heart section (same source tag,
    # naturally co-displayed). Empty when feature flag is off.
    _merge_leg("chunk", _chunks_to_pipeline(acc.chunk_results))
    _merge_leg("heart_graph", _heart_graph_to_pipeline(acc.heart_graph_decisions, settings))
    # Path A: non-decision neighbors land in the same stage-order slot as the
    # decision-only graph results so subsequent ``rerank_by_score`` reorders
    # them uniformly with everything else.
    _merge_leg("heart_graph_memory", _heart_graph_memory_to_pipeline(
        acc.heart_graph_memory_neighbors, settings,
    ))
    _merge_leg("brain", _decisions_to_pipeline(acc.decision_results))
    # P1.1: batch-resolve source_episode_id for fact-type results so the
    # formatter can session-group the Heart section. Episodes already carry
    # their id as the session; chunks got their episode_id from the chunk
    # search query. Facts need a follow-up lookup.
    # Codex round-5 P2: gated behind the consumer flag so the extra
    # DB round-trip doesn't run on every recall when the feature is off.
    if getattr(settings, "session_group_heart_section", False):
        results = await _attach_fact_source_episodes(
            heart,
            results,
            stage_errors=acc.stage_errors,
            stage_error_msgs=acc.stage_error_msgs,
        )

    # P2: graph-adjacency boost (gbrain-inspired). When connected via
    # sleep-built edges (F040), candidates reinforce each other. Gated
    # by feature flag; default off.
    if getattr(settings, "graph_adjacency_boost_enabled", False):
        alpha = float(getattr(settings, "graph_adjacency_boost_alpha", 0.15))
        _pre_boost = {(r.id, r.type): r.score for r in results}
        results = await _apply_graph_adjacency_boost(
            brain,
            results,
            alpha=alpha,
            stage_errors=acc.stage_errors,
            stage_error_msgs=acc.stage_error_msgs,
        )
        for r in results:
            before = _pre_boost.get((r.id, r.type))
            if before is not None and before != r.score:
                tr.mutate(r.id, r.type, "adjacency_boost", before, r.score)
    _m = len(results)
    results.extend(_graph_expanded_to_pipeline(acc.graph_expanded, settings))
    _tr_entries("graph_expanded", _m)

    # R3.3 (F085): keyed fact leg assembly. Additive-only placement — each
    # keyed hit is inserted before the first existing result with a strictly
    # lower score. Only keyed hits move; every existing result keeps its
    # relative order — attribution-clean for the MAB flag-on/off A/B, and
    # works identically on the rerank=False (multi_turn_eval) and
    # rerank=True (retrieval_runner) paths. When rerank_by_score=True the
    # later global sort yields the same final order. A tail-append would
    # sit at position 11+ under the rerank=False default and be sliced off
    # by [:top_k] — the leg would measure as a no-op on the acceptance
    # harness. No-op (empty acc.keyed_results) when the flag is off.
    existing_ids = {r.id for r in results}
    keyed, acc.n_keyed_dup = _keyed_to_pipeline(acc.keyed_results, settings, existing_ids)
    for kr in keyed:
        pos = next(
            (i for i, r in enumerate(results) if (r.score or 0.0) < kr.score),
            len(results),
        )
        results.insert(pos, kr)
        tr.add(kr.id, kr.type, "keyed", score=kr.score, rank=pos + 1,
               content=kr.description)
    # Deduped keyed hits are NOT recorded as drops: the item is still in the
    # result set under whichever leg found it first, so it is corroboration,
    # not a loss. Counting it as a drop would overstate retrieval failure.
    tr.leg("keyed", attempted=acc.keyed_leg_used, n_returned=len(keyed),
           n_deduped=acc.n_keyed_dup)

    # R3v2: round-2 keyed assembly — same additive-only, score-ordered
    # insertion pattern as round 1 above, run strictly after it so round-2
    # hits land after round-1 hits positionally (band is derived below
    # round-1's floor, so this also falls out of the score comparison).
    existing_ids.update(r.id for r in keyed)  # arch-P2-2: single source of truth
    # codex r3: K2 selection happens HERE, not in Stage 1.6 — only here is
    # existing_ids complete across every leg (heart/graph/decisions/chunks/
    # r1-keyed). acc.keyed_r2_results is the FULL ranked candidate list from
    # the stage (unsliced); filter it against existing_ids first, THEN take
    # the top K2 of what remains. Selecting K2 before this point could let a
    # candidate already surfaced elsewhere consume the only K2 slot and get
    # dropped right here — silently wasting the slot instead of giving it to
    # a fresh hop candidate ranked just below it.
    #
    # codex r4: ALSO filter against the F071 exclude_ids set (facts already
    # in the current turn's system prompt) for the exact same reason — a
    # top-ranked hop fact that happens to be F071-excluded would otherwise
    # consume the only K2 slot and die at the F071 filter below (:450-455),
    # instead of a fresh candidate. Round-1 keyed deliberately does NOT
    # pre-filter against F071 (v1's accepted convention — n_keyed is
    # documented as counting "BEFORE the F071 exclude_ids filter"); round-2
    # does, because its selection already happens here at assembly where
    # the F071 set is available, and K2 slots are scarce enough that
    # wasting one on a candidate already known to be excluded is a real
    # loss round-1's plain allotment doesn't share.
    ranked_r2 = acc.keyed_r2_results
    f071_fact_excludes = (exclude_ids or {}).get("fact", set())
    filtered_r2 = [
        r for r in ranked_r2
        if r.id not in existing_ids and str(r.id) not in f071_fact_excludes
    ]
    acc.n_keyed_r2_dup = len(ranked_r2) - len(filtered_r2)
    k2 = getattr(settings, "keyed_fact_leg_k2", 8)
    r2_survivors = filtered_r2[:k2]
    if r2_survivors:
        await heart.facts.track_access([r.id for r in r2_survivors], _TRACK_ACCESS_AWAITED_RETRY_MS)
    keyed_r2, extra_r2_dup = _keyed_r2_to_pipeline(r2_survivors, settings, existing_ids)
    # redundant belt (mirrors codex r1's vocab-filter pattern): r2_survivors
    # is already disjoint from existing_ids by construction above, so this
    # should always be 0 — kept for defense if that invariant ever breaks.
    acc.n_keyed_r2_dup += extra_r2_dup
    for kr in keyed_r2:
        pos = next(
            (i for i, r in enumerate(results) if (r.score or 0.0) < kr.score),
            len(results),
        )
        results.insert(pos, kr)
        tr.add(kr.id, kr.type, "keyed_r2", score=kr.score, rank=pos + 1,
               content=kr.description)
    if acc.keyed_r2_ran:
        tr.leg("keyed_r2", attempted=True, n_returned=len(keyed_r2),
               n_deduped=acc.n_keyed_r2_dup,
               skip_reason="truncated" if acc.keyed_r2_truncated else None)

    # codex r3: ONE combined telemetry line at assembly, carrying both the
    # stage-time counters (threaded through the accumulator) and the
    # assembly-time selection count — "selected" can only be known here,
    # after cross-leg dedup. Fires only when round 2 was attempted (mirrors
    # chunks_searched's "eligible AND attempted" semantics).
    if acc.keyed_r2_ran:
        logger.info(
            "keyed_r2: r1_hits=%d keys_examined=%d candidates=%d selected=%d truncated=%s",
            len(acc.keyed_results), acc.keyed_r2_keys_examined,
            acc.keyed_r2_candidates, len(keyed_r2), acc.keyed_r2_truncated,
        )

    # F086: exemplar leg assembly — same additive-only, score-ordered
    # insertion pattern as the keyed leg above. existing_ids is recomputed
    # fresh here (rather than reusing the keyed block's set) since keyed_r2
    # rows were inserted into ``results`` after that set was captured.
    # No-op (empty acc.exemplar_hits) when the flag is off or nothing
    # cleared the similarity floor.
    n_exemplar_dup = 0
    exemplar_rows: list[PipelineResult] = []
    if acc.exemplar_hits:
        # Codex r10: universal replace-at-merge. The leg fired with post-floor
        # hits, so those exemplar facts must render ONLY in the dedicated
        # examples block — never doubled under Heart Memory. Any leg can surface
        # an exemplar fact UNTAGGED into `results`: Stage 1 (ordinary recall),
        # Stage 2b (graph neighbors — `extracted_from` edges exist because
        # exemplar ingest sets source_episode_id), or spreading/Stage 4. Remove
        # every such untagged row whose id is in the post-floor fetched-hit set,
        # regardless of which stage added it, then re-insert them as tagged rows
        # below. Replacement-guaranteed (r2 lesson): the block only runs when the
        # leg fired with post-floor hits (`acc.exemplar_hits`), so a fetch
        # failure / all-below-floor leaves `results` untouched. `existing_ids` is
        # recomputed AFTER the removal so the score-banded insertion sees the
        # pruned list.
        fetched_ids = {h.id for h in acc.exemplar_hits}
        for r in results:
            if r.id in fetched_ids and r.metadata.get("retrieval_leg") != "exemplar":
                tr.drop(r.id, r.type, REPLACED_AT_MERGE, "exemplar_fetched_strip")
        results = [r for r in results if not (r.id in fetched_ids and r.metadata.get("retrieval_leg") != "exemplar")]
        # Codex r15: source-aware strip. The fetched-set strip above misses an
        # exemplar-source row that ordinary recall (BM25/hybrid, or beyond the
        # leg's top-K / below the floor) surfaced UNTAGGED but is NOT in the
        # fetched set — it would linger in Heart Memory next to the examples
        # block. Once the block renders it is the SOLE exemplar surface, so drop
        # EVERY remaining untagged exemplar-source fact (rows the leg judged
        # not-nearest don't belong in Heart Memory). Only runs here, inside the
        # `if acc.exemplar_hits:` guard — leg not-fired / failed / zero-hits is
        # untouched.
        remaining_fact_ids = [
            r.id for r in results if r.type == "fact" and r.metadata.get("retrieval_leg") != "exemplar"
        ]
        try:
            stray_exemplar_ids = await heart.facts.exemplar_ids_among(remaining_fact_ids)
        except Exception as exc:
            # Skip only the stray strip; the fetched exemplars still render.
            logger.warning("exemplar stray-strip lookup failed; strays stay in place", exc_info=True)
            note_stage_error(acc.stage_errors, acc.stage_error_msgs, "exemplar_strip", exc)
            stray_exemplar_ids = set()
        if stray_exemplar_ids:
            # Distinct from the fetched-set strip above — collapsing the two
            # into one disposition would hide which rule removed the row.
            for r in results:
                if r.type == "fact" and r.id in stray_exemplar_ids:
                    tr.drop(r.id, r.type, REPLACED_AT_MERGE, "exemplar_stray_strip")
            results = [r for r in results if not (r.type == "fact" and r.id in stray_exemplar_ids)]
        existing_ids = {r.id for r in results}
        exemplar_rows, n_exemplar_dup = _exemplar_to_pipeline(acc.exemplar_hits, settings, existing_ids)
        for er in exemplar_rows:
            pos = next(
                (i for i, r in enumerate(results) if (r.score or 0.0) < er.score),
                len(results),
            )
            results.insert(pos, er)
            tr.add(er.id, er.type, "exemplar", score=er.score, rank=pos + 1,
                   content=er.description)
        tr.leg("exemplar", attempted=True, n_returned=len(exemplar_rows),
               n_deduped=n_exemplar_dup)

    # Attach contradiction links to matching results
    if acc.contradictions:
        _attach_contradictions(results, acc.contradictions)

    # §1: recency conflict resolution (same-subject facts with conflicting
    # event_dates; the later-stated one is current). Runs on the full
    # cross-leg candidate set with contradiction links
    # present, BEFORE the rerank_by_score sort below.
    if getattr(settings, "recency_resolver_enabled", False):
        _pre_recency = {(r.id, r.type): r.score for r in results}
        results = _resolve_recency_conflicts(results, settings)
        # Superseded facts are DEMOTED, never removed — so this is a score
        # mutation, not a drop. Recording it as a drop would claim the fact
        # left the result set when it is still there, ranked lower and tagged.
        for r in results:
            before = _pre_recency.get((r.id, r.type))
            if before is not None and before != r.score:
                tr.mutate(r.id, r.type, "recency_resolver", before, r.score,
                          reason=SUPERSEDED)

    # F105 Task 8: raise the candidates spreading reached, before the sort
    # below turns a raise into a rank gain. After the recency resolver: both
    # multiply the score, so the order only matters at the clamp to 1.
    if acc.spreading_rescore:
        results = _apply_spreading_rescore(
            results, acc.spreading_rescore,
            float(getattr(settings, "spreading_rescore_beta", 0.15)), tr,
        )

    # F065 follow-up (2026-05-23): optional score-based merge.
    #
    # The default stage-order assembly above places graph-expanded items
    # AFTER heart_results in the concatenated list — so they always sit
    # at position 11+ for a top-K=10 reader, no matter how high their
    # scores are. That makes every graph-touching feature (F022 spreading
    # activation, F030 MMR-after-graph, F065 inferred-edge penalty)
    # invisible to a top-K=10 eval.
    #
    # When ``rerank_by_score=True``, we stably re-sort by score descending
    # (Python's sort is stable, so equal scores preserve stage order as
    # a tiebreaker). Default ``False`` keeps the `recall_deep` tool output
    # byte-identical to its committed snapshot — only callers that opt in
    # (the F051 harness today) see the new behavior. When we're confident
    # the merged ordering is preferable in production too, the default
    # can be flipped and the snapshot regenerated.
    if rerank_by_score:
        results.sort(key=lambda r: r.score or 0.0, reverse=True)

    # F071: drop results whose id is already in the system prompt for this
    # turn. Applied AFTER all scoring (rerank, MMR, CE inside heart.recall)
    # so the LLM sees the next-best alternatives — not the items below the
    # now-excluded head. Type-keyed so a UUID collision across types
    # (defensive, won't happen in practice) doesn't cross-filter.
    # Counter is per-PipelineStats (per-call), so concurrent calls don't race.
    excluded_in_context = 0
    if exclude_ids:
        before = len(results)
        for r in results:
            if str(r.id) in exclude_ids.get(r.type, set()):
                tr.drop(r.id, r.type, F071_EXCLUDED, "f071_cross_context_dedup")
        results = [
            r for r in results
            if str(r.id) not in exclude_ids.get(r.type, set())
        ]
        excluded_in_context = before - len(results)

    # The calling conversation's own episode and dialogue chunks: the model
    # already has that conversation, so a search from it must not return it.
    # Here, after every leg has merged, because the graph and spreading legs
    # reach episodes and chunks by edges, not only the search legs.
    excluded_own_session = 0
    if own_session:
        before = len(results)
        for r in results:
            if str(r.id) in own_session.get(r.type, ()):
                tr.drop(r.id, r.type, FILTER_DROPPED, "own_session")
        results = [r for r in results if str(r.id) not in own_session.get(r.type, ())]
        excluded_own_session = before - len(results)

    # F105 Task 6: bound the spreading rows. After F071, so a row F071 removed
    # does not take a slot; before the reactivation read, so a cut row is not
    # treated as co-retrieved. It selects by score, so the sort above does not
    # change which rows survive. The cut is reported on the spreading leg below.
    n_budget_cut: int | None = None
    if getattr(settings, "spreading_budget_enabled", False):
        before = len(results)
        results = _apply_spreading_budget(results, settings, tr)
        n_budget_cut = before - len(results)

    # recall_deep_decision_grouping: one row per (type, id), then near-duplicate
    # decisions as one row. After the filters, so a filtered row is never a
    # representative; before the cap, so a group takes one slot.
    results = await _group_decisions(brain, results, settings, tr, memory_types or ["all"], query, acc)
    # Correction labels, conversation dates, one chunk per conversation (three
    # switches, default off): after every filter, so only served rows are
    # compared, and before the cap, so a dropped duplicate takes no slot.
    results = await _apply_source_rules(
        heart, results, settings, tr, search_types=memory_types or ["all"],
        stage_errors=acc.stage_errors, stage_error_msgs=acc.stage_error_msgs,
    )

    # recall_deep_max_items / recall_deep_type_min: after every filter, so a
    # filtered row takes no slot; before the lookups below, so only served rows
    # cost one, and before the reactivation read, so a cut row is not treated
    # as co-retrieved. Off (0) returns ``results`` itself.
    # Order before this cap (recall quality review 2026-12-12): visibility and
    # path relevance, merged ids with provenance, decision grouping (design A:
    # a group must take one slot, so it runs above this line), chunk
    # selection, corrections; then the cap. Contradiction warnings need no
    # recheck here: the formatter words an edge whose other end was cut as
    # one-end ("..., not shown here"); the cap rewords a correction label
    # whose fact it cut the same way.
    results = _apply_max_items(results, settings, tr, memory_types or ["all"])

    # K-6: the dated sources of the top merged facts. After every sort and
    # filter, so the slots go to facts that are served; scores are untouched.
    if getattr(settings, "recall_merge_history_enabled", False):
        results = await _attach_merge_history(
            heart,
            results,
            int(getattr(settings, "recall_merge_history_max", 6)),
            stage_errors=acc.stage_errors,
            stage_error_msgs=acc.stage_error_msgs,
        )

    # K-13: graph-reached facts arrive without their source; look it up so the
    # marker covers every fact line. After every filter, so only served rows cost
    # a lookup, and only when the marker is on.
    if getattr(settings, "fact_source_marker_enabled", False) is True:
        results = await _attach_fact_sources(
            heart,
            results,
            stage_errors=acc.stage_errors,
            stage_error_msgs=acc.stage_error_msgs,
        )
    else:
        # With the marker off only an outside fact is marked, so nothing is looked up while there is none. A lookup that
        # fails says nothing in the answer.
        results = await _attach_fact_sources(heart, results, only_always_marked=True)

    # F044 v1.1: record edges among the final co-retrieved set as STC recall
    # reactivations. Read-only here (one query); the ltp write is deferred to
    # the sleep flush, so the recall path stays write-free.
    if (
        getattr(settings, "tinyhippo_lite_enabled", False)
        and getattr(settings, "tinyhippo_recall_touch_enabled", False)
    ):
        await _record_recall_reactivation(
            brain,
            results,
            stage_errors=acc.stage_errors,
            stage_error_msgs=acc.stage_error_msgs,
        )

    # F091: leg summaries for the stages that mark themselves in
    # ``attempted_legs``. Reported here (not at each stage) because
    # ``attempted_legs`` is the producer's own answer to "did this run",
    # which no combination of config flags can reconstruct — the one-hop
    # fallback, for one, is skipped based on runtime spreading success.
    # ``acc.graph_expanded`` is filled by EITHER spreading activation OR the
    # 1-hop fallback — never both — and `_tr_entries` tags every one of those
    # candidates `entry_leg="graph_expanded"`. So the yield is reported under
    # THAT name, or candidates reference a leg that has no record. The
    # mechanism legs `spreading_activation` / `brain_graph` then get their own
    # yield below, marked ``counted_in="graph_expanded"`` so a reader knows the
    # two numbers are the same rows. They used to carry no count at all, which
    # `Leg` stored as 0 and the dashboard showed as "ran, found nothing" on
    # every retrieval where spreading supplied the whole graph expansion.
    _leg_counts = {
        "heart_primary": len(acc.heart_results),
        "chunk": len(acc.chunk_results),
        "heart_graph": len(acc.heart_graph_decisions),
        "heart_graph_memory": len(acc.heart_graph_memory_neighbors),
        "brain": len(acc.decision_results),
        "graph_expanded": len(acc.graph_expanded),
    }
    _attempted = set(acc.attempted_legs)
    # Emit the graph_expanded leg whenever it produced rows, even though no
    # stage adds that literal name to attempted_legs (the stages mark the
    # MECHANISM: brain_graph or spreading_activation).
    if acc.graph_expanded:
        _attempted.add("graph_expanded")
    for _leg_name in _attempted:
        # ``.get(name)`` -> None, NOT 0, for legs absent from _leg_counts.
        # keyed / keyed_r2 / exemplar report their own counts at assembly
        # (they are the only legs whose yield is known there), and they are
        # ALSO in attempted_legs — so defaulting to 0 here overwrote a
        # correct count with zero. ``leg()`` treats None as "leave it alone".
        # brain_graph / spreading_activation land here with None and are given
        # their yield just below.
        tr.leg(_leg_name, attempted=True, n_returned=_leg_counts.get(_leg_name))
    # Each mechanism reports the ``acc.graph_expanded`` rows it appended.
    # Spreading rows are exactly those with edge_relation "spreading_activation"
    # (Stage 4 builds them so); the 1-hop fallback owns the rest. Counting by
    # row rather than by `spreading_activation_used` stays exact when spreading
    # raises after appending some rows and the fallback then appends more to
    # the same list. Spreading that ran but resolved nothing reports a true 0.
    _n_spread = sum(
        1 for n in acc.graph_expanded if n.edge_relation == "spreading_activation"
    )
    # `n_dropped` is the F105 budget's cut (None, left alone, with it off).
    # Reported here rather than at the cut, so the budget cannot create a
    # spreading leg on a retrieval where spreading never ran.
    if "spreading_activation" in _attempted:
        tr.leg("spreading_activation", attempted=True,
               n_returned=_n_spread, n_dropped=n_budget_cut,
               counted_in="graph_expanded")
    if "brain_graph" in _attempted:
        tr.leg("brain_graph", attempted=True,
               n_returned=len(acc.graph_expanded) - _n_spread,
               counted_in="graph_expanded")
    # recall_deep_disabled_legs that _run_stages did not run at all (the
    # merged legs are marked in _merge_leg; parent_episode by the tool).
    for _leg_name in ("keyed", "keyed_r2", "exemplar", "graph_expanded"):
        if _leg_name in disabled:
            tr.leg(_leg_name, attempted=False, skip_reason="disabled")
    for _stage, _n_err in acc.stage_errors.items():
        # ``stage_errors`` is not purely errors: Stage 2b files its
        # corroboration counter there (``*_duplicates``, documented at :1343 as
        # "signal, not noise" — the graph reaching an item direct search already
        # found). Reporting those as errors put a red "9 error(s)" on the
        # dashboard for a healthy retrieval. They are dedup counts, which is
        # exactly what ``n_deduped`` means.
        if _stage.endswith("_duplicates"):
            tr.leg(_stage[: -len("_duplicates")], attempted=True, n_deduped=_n_err)
        else:
            _msg = acc.stage_error_msgs.get(_stage)
            tr.leg(_stage, attempted=True, error=f"{_n_err} error(s): {_msg}" if _msg else f"{_n_err} error(s)")

    # C1: drain the chunk leg's discard set LAST — after every other leg has
    # claimed its slots against the shared `max_candidates` budget, and after
    # `_tr_entries("chunk", ...)` has registered the SURVIVORS with their
    # snippets (first-wins would otherwise leave them content-less).
    #
    # `n_dropped` is set unconditionally and is EXACT; the per-candidate rows
    # below are sampled and capped. That split is what keeps an absence
    # meaningful: a gold chunk missing from the array might be a sampling or
    # cap artifact, but the count never lies about how many the leg cut.
    # A4: the chunk leg's keyword counts. Only when the helper really ran a
    # hybrid_search (the vector-only branch appends nothing), so a leg that never
    # queried keywords is not reported as having zero keyword hits.
    _chunk_kw_summary = summarize_keyword_stats(acc.chunk_keyword_stats)
    if _chunk_kw_summary:
        tr.leg("chunk", attempted=True, **_chunk_kw_summary)
    if acc.chunk_dropped:
        tr.leg("chunk", attempted=True, n_dropped=len(acc.chunk_dropped))
        _served_keys = {(r.id, r.type) for r in results}
    else:
        _served_keys = frozenset()
    for _cid, _vrank, _krank, _score, _stage in acc.chunk_dropped:
        # Skip anything another leg already delivered. Stage 2b surfaces
        # chunk-type neighbours when `heart_graph_all_types_enabled` is on
        # (it is, in both env files), so a chunk the merge cut can still reach
        # the model by a different road. Dropping it here would make
        # `finalize` override to `rendered` with
        # `restored_from="sliced_off@chunk_rrf_merge"` — a rescue badge naming
        # a leg the item did not come back through. The cut still happened and
        # `n_dropped` above still counts it; only the misattribution is
        # suppressed.
        if (_cid, "chunk") in _served_keys:
            continue
        tr.add(_cid, "chunk", "chunk", score=_score,
               # Prefer the vector rank, fall back to keyword: on the
               # keyword-only exit `vector_results` is empty by construction,
               # so insisting on `_vrank` would record entry_rank=None for
               # EVERY row that exit exists to capture. Both ranks survive in
               # the tuple; this is only which one heads the candidate row.
               rank=_vrank if _vrank is not None else _krank)
        tr.drop(_cid, "chunk", _CHUNK_DROP_DISPOSITIONS.get(_stage, UNACCOUNTED),
                f"chunk_{_stage}")

    # recall_deep_disabled_legs: a disabled leg that ran had its rows left out
    # at the merge. Registered last, like the chunk discards, so a row another
    # leg served keeps that leg's name (first-wins) and is skipped here; every
    # other row is recorded dropped, and n_dropped counts all of the leg's rows
    # (the chunk leg's on top of its merge discards).
    if disabled_rows:
        _served_keys = {(r.id, r.type) for r in results}
        for _leg_name, _rows in disabled_rows.items():
            for offset, r in enumerate(_rows):
                if (r.id, r.type) in _served_keys:
                    continue
                tr.add(r.id, r.type, _leg_name, score=r.score, rank=offset + 1, content=r.description)
                tr.drop(r.id, r.type, FILTER_DROPPED, "recall_deep_disabled_legs")
            _prior = len(acc.chunk_dropped) if _leg_name == "chunk" else 0
            tr.leg(_leg_name, attempted=False, n_dropped=_prior + len(_rows))

    # Graph-only hits bypass Brain.query and carry no decision summary.
    graph_decisions = [r for r in results if r.type == "decision" and r.source != "brain"]
    if graph_decisions:
        try:
            async with brain.db.session() as session:
                changes = await changes_for(session, brain.agent_id, [r.id for r in graph_decisions])
            for row in graph_decisions:
                if row.id in changes:
                    row.metadata["basis_warning"] = format_changes(changes[row.id])
        except Exception:
            logger.warning("Could not check graph decision evidence", exc_info=True)

    tr.finalize(results, duration_ms=(time.monotonic() - _t0) * 1000.0)

    stats = PipelineStats(
        ce_reranked=False,  # CE rerank happens inside heart.recall already
        mmr_applied=False,  # MMR happens inside heart.recall already
        graph_expansion_used=acc.graph_expansion_used,
        spreading_activation_used=acc.spreading_activation_used,
        contradiction_checks_ran=acc.contradiction_checks_ran,
        chunks_searched=acc.chunks_searched,  # F067 observability
        n_heart_results=len(acc.heart_results),
        n_brain_results=len(acc.decision_results),
        n_graph_expanded=len(acc.graph_expanded),
        n_stage_errors=dict(acc.stage_errors),
        stage_error_msgs=dict(acc.stage_error_msgs),
        contradiction_edges=list(acc.contradictions),
        excluded_in_context=excluded_in_context,  # F071
        excluded_own_session=excluded_own_session,
        attempted_legs=frozenset(acc.attempted_legs),
        coherent_ranking_applied=acc.coherent_ranking_applied,  # F080: reflects the filter actually running (search_all only)
        keyed_leg_used=acc.keyed_leg_used,  # R3.3 (F085)
        n_keyed=len(keyed),
        n_keyed_dup=acc.n_keyed_dup,
        n_keyed_r2=len(keyed_r2),  # R3v2
        n_keyed_r2_dup=acc.n_keyed_r2_dup,  # R3v2
        keyed_r2_truncated=acc.keyed_r2_truncated,  # R3v2
        exemplar_leg_used=acc.exemplar_leg_used,  # F086
        n_exemplar=len(exemplar_rows),  # F086
        n_exemplar_dup=n_exemplar_dup,  # F086
    )
    return results, stats


# ---------------------------------------------------------------------------
# Stage execution — mirrors nous/api/tools.py::recall_deep (pre-refactor) exactly
# ---------------------------------------------------------------------------


async def _run_stages(
    query: str,
    heart: "Heart",
    brain: "Brain",
    settings: "Settings",
    limit: int,
    memory_types: list[str] | None,
    residual_activations: dict[UUID, float] | None = None,
    apply_mmr: bool | None = None,
    date_window: "object | None" = None,
    exclude_ids: dict[str, set[str]] | None = None,
    trace: object | None = None,
) -> _PipelineAccumulator:
    acc = _PipelineAccumulator()
    tr = trace if trace is not None else NULL_TRACE
    # recall_deep_disabled_legs: the legs below whose output nothing else reads
    # (keyed, keyed_r2, exemplar, graph_expanded) are not run at all.
    disabled = disabled_legs(settings)

    # Determine which types to search
    search_types = memory_types or ["all"]
    search_all = "all" in search_types

    # ------------------------------------------------------------------
    # Stage 1: Heart memory search
    # ------------------------------------------------------------------
    heart_types: list[str] = []
    if search_all or any(
        t in search_types for t in ["episode", "fact", "procedure", "censor"]
    ):
        if search_all:
            heart_types = ["episode", "fact", "procedure", "censor"]
        else:
            heart_types = [
                t
                for t in search_types
                if t in ["episode", "fact", "procedure", "censor"]
            ]

        # F080: coherent ranking makes the IMPLICIT recall pool knowledge-only.
        # Censors and procedures are excluded from the default ("all") search —
        # they have dedicated surfaces and would otherwise compete on incomparable
        # score scales (raw-cosine censor floor >=0.7; procedure utility boost >1.0).
        # Gated on ``search_all`` so an EXPLICIT memory_types=["procedure"]/["censor"]
        # request is still honored (the advertised tool contract + procedure-only
        # eval probes, codex P1). recall_deep-only — the cognitive path uses per-type
        # search_*, not heart.recall.
        if search_all and getattr(settings, "coherent_ranking_enabled", False):
            # F091: a TYPE-level drop — these are removed before search runs,
            # so there are no candidates to attribute it to. Recorded on its
            # own channel rather than inferred from an absence.
            for _excluded in ("censor", "procedure"):
                if _excluded in heart_types:
                    tr.exclude_type(_excluded, "f080_coherent_ranking")
            heart_types = [t for t in heart_types if t not in ("censor", "procedure")]
            acc.coherent_ranking_applied = True

        if heart_types:
            acc.searched_heart = True
            acc.attempted_legs.add("heart_primary")
            acc.heart_types_searched = heart_types
            # F091: collect what Heart's final [:limit] cut. That is the single
            # largest drop on this path — per-type fetch is limit*2 across up to
            # four types — and without it n_candidates could equal n_rendered on
            # a crowded corpus, hiding the principal loss entirely.
            # Gated on `tr.enabled`: Heart takes `dropped_out is not None` as
            # the signal to snapshot `merged` before its cut (heart.py:1205).
            # Passing the list unconditionally made every retrieval pay for
            # that copy — plus a set build and a filtering pass — even with
            # telemetry off, which is exactly the cost the master flag is
            # supposed to buy back.
            _heart_cut: list = []
            # A4: same gate as `_heart_cut`; installed around the call, so no
            # Heart / manager signature carries it.
            _heart_kw: list = []
            heart_results = await with_keyword_stats(
                _heart_kw if tr.enabled else None,
                heart.recall(
                query, limit=limit, types=heart_types,
                dropped_out=_heart_cut if tr.enabled else None,
                residual_activations=residual_activations,  # F055
                apply_mmr=apply_mmr,  # F030.2
                date_window=date_window,  # F075 L3
                # N1: per-leg failures inside recall are fail-open and were
                # previously invisible here. Passing the accumulator's dict
                # surfaces them as n_stage_errors["heart_recall_<type>"],
                # so a crashed fact leg no longer looks like an empty one.
                stage_errors=acc.stage_errors,
                stage_error_msgs=acc.stage_error_msgs,
                ),
            )
            acc.heart_results = list(heart_results or [])
            # A4: how many of the per-type keyword sub-queries found nothing. NB
            # this creates the `heart_primary` leg during the stage, earlier than
            # before, so the order of the `legs` array changes (rankings do not).
            _heart_kw_summary = summarize_keyword_stats(_heart_kw)
            if _heart_kw_summary:
                tr.leg("heart_primary", attempted=True, **_heart_kw_summary)
            # F091: register SURVIVORS FIRST. `add` is first-wins and refuses
            # new ids once max_candidates is reached, so registering the cut
            # set first let the losers consume every slot — the survivors then
            # never entered the trace at all, `finalize` could not mark them,
            # and the row read "N entered -> 0 reached the model, N dropped at
            # a gate". A manufactured total loss, on exactly the sampled rows
            # an operator opens for candidate detail. The later assembly-time
            # `_tr_entries("heart_primary", ...)` is a harmless no-op for these.
            for _hr in acc.heart_results:
                tr.add(_hr.id, _hr.type, "heart_primary",
                       score=getattr(_hr, "score", None),
                       content=getattr(_hr, "summary", None))
            for _cut in _heart_cut:
                tr.add(_cut.id, _cut.type, "heart_primary",
                       score=getattr(_cut, "score", None),
                       content=getattr(_cut, "summary", None))
                tr.drop(_cut.id, _cut.type, SLICED_OFF, "heart_recall_limit")

    # ------------------------------------------------------------------
    # Stage 1.5: F067 episode chunks (opt-in; default off)
    # ------------------------------------------------------------------
    # Chunks are searched when memory_types includes "all" or "fact"
    # (chunks are conceptually fact-adjacent and ride on the same gate as
    # facts). We deliberately do NOT gate on `"chunk" in search_types`
    # because the legacy formatter's heart_section_eligible only checks
    # episode/fact/procedure/censor — a caller passing memory_types=["chunk"]
    # would otherwise retrieve chunks that the formatter silently drops.
    if getattr(settings, "episode_chunks_enabled", False) and (
        search_all or "fact" in search_types
    ):
        # Mark BEFORE the try so PipelineStats can distinguish "flag off"
        # (chunks_searched stays False) from "flag on but stage failed"
        # (chunks_searched True + n_stage_errors["chunk_recall"] non-zero).
        acc.chunks_searched = True
        try:
            acc.chunk_results = await with_keyword_stats(
                acc.chunk_keyword_stats if tr.enabled else None,
                _search_episode_chunks(
                heart=heart,
                query=query,
                agent_id=heart.agent_id,
                # FLAT allotment — deliberately NOT min(setting, limit * 2).
                # That clamp made the setting inert above 2x the caller's
                # limit: prod ran NOUS_EPISODE_CHUNK_RECALL_LIMIT=30 against
                # recall_deep's default limit=10 and retrieved 20 the whole
                # time it was set.
                #
                # Do not reintroduce a multiplier. Widening it only moves the
                # failure — any K yielding the configured value at limit=10
                # re-caps an operator who configures more than 10*K. A per-leg
                # allotment and a per-call limit are different concepts;
                # conflating them IS the bug.
                limit=settings.episode_chunk_recall_limit,
                settings=settings,
                # The helper marks "chunk" only where it actually queries —
                # the vector path returns early with no embedder/vector.
                attempted=acc.attempted_legs,
                # C1: gated on `tr.enabled`, NOT on candidate sampling.
                #
                # Gating this on `tr.capturing` (as an earlier revision did, to
                # avoid building tuples the sampled `add` would discard) meant
                # the sink stayed empty on the ~90% of unsampled retrievals —
                # so `Leg.n_dropped` read 0 and every one of those rows
                # asserted the chunk leg dropped NOTHING. That is the precise
                # failure the count exists to prevent: an always-on exact
                # number silently becoming a mostly-zero one, corrupting any
                # window-level aggregate built on it.
                #
                # The count is the load-bearing property; the CPU is not. This
                # is ~180 dict/set operations immediately after two SQL
                # round-trips. `tr.add` still no-ops on unsampled rows, so only
                # the tuples are wasted, and only briefly.
                dropped_out=acc.chunk_dropped if tr.enabled else None,
                # A failed query embed on the hybrid path is counted as
                # chunk_embed_fallback (keyword-only), like the heart legs.
                stage_errors=acc.stage_errors,
                stage_error_msgs=acc.stage_error_msgs,
                ),
            )
            if not getattr(settings, "chunk_hybrid_search_enabled", False):
                # C1: the vector-only branch's cut is pushed into SQL, so it
                # has no in-memory surplus and captures nothing. Declare that,
                # rather than letting an empty discard set read as "nothing
                # was dropped" — the silent zero this capture exists to stop.
                #
                # attempted=False is REQUIRED, not cosmetic: `leg()` defaults
                # it True and ORs it stickily, and the no-embedder path returns
                # without ever querying. Passing True here would report the leg
                # as attempted-and-silent on a run where it never ran — exactly
                # what `_search_episode_chunks`'s docstring warns the call site
                # not to do. The loop at the end of assembly ORs it back to
                # True on runs where the helper really did mark it.
                tr.leg(
                    "chunk", attempted=False,
                    skip_reason=(
                        "vector-only path: cut pushed into SQL, "
                        "no in-memory surplus"
                    ),
                )
        except Exception as exc:
            # C1: `dropped_out` is populated INSIDE hybrid_search, before the
            # content fetch that may have just raised. Leaving it populated
            # would report ~150 candidates as `sliced_off@chunk_rrf_merge` for
            # a retrieval that actually died on a DB error filed under a
            # DIFFERENT leg name — an operator reading the disposition
            # histogram would raise the chunk allotment to fix a fetch failure.
            # A bound that fabricates a confident wrong reading is worse than
            # no bound.
            acc.chunk_dropped.clear()
            acc.chunk_keyword_stats.clear()
            # Match the sibling stages' pattern (spreading_activation,
            # decision_neighbors): log + count. Non-eval callers (recall_deep
            # tool) discard the stats counter, so the log is the operator's
            # only signal that chunk recall is broken.
            logger.warning(
                "F067: chunk_recall failed for agent=%s query=%r "
                "(non-fatal, no chunk results this turn)",
                heart.agent_id, query[:80], exc_info=True,
            )
            note_stage_error(acc.stage_errors, acc.stage_error_msgs, "chunk_recall", exc)

    # ------------------------------------------------------------------
    # Stage 1.6 (R3.3, F085): keyed fact leg — land-dark, flag + entity-
    # presence gated (NOT frame-gated: the eval harness has no frame concept).
    # Gated on the same search_all/"fact" condition as Stage 1.5's chunk leg
    # (codex P2): a memory_types=["episode"] request has no fact-shaped
    # consumer for these hits, so skip the vocab lookup + DB query entirely.
    # ------------------------------------------------------------------
    # Disabling "keyed" skips both rounds: round 2 hops from round 1's hits.
    if getattr(settings, "keyed_fact_leg_enabled", False) and "keyed" not in disabled and (
        search_all or "fact" in search_types
    ):
        try:
            vocab = await heart.facts.entity_key_vocabulary()
            candidates = extract_entity_candidates(query, vocab=vocab)
            if candidates:
                # Marked here, not at the block: a query yielding no entity
                # candidates never reaches the fetch, and reporting it as a
                # keyed leg that ran and found nothing is the same false
                # attribution corrected for the graph seed loops.
                acc.attempted_legs.add("keyed")
                acc.keyed_leg_used = True
                # Recall quality B: rare keys first, common keys give way. Round 1 only:
                # round 2 hops from these rows and never re-queries the request's own keys.
                rare_first = {}
                if getattr(settings, "keyed_fact_leg_rare_first_enabled", False):
                    rare_first["common_key_limit"] = int(getattr(settings, "keyed_fact_leg_common_key_limit", 25))
                    # F071 drops these after the merge: a rare hit among them must not push the common keys out
                    rare_first["exclude_fact_ids"] = {UUID(s) for s in (exclude_ids or {}).get("fact", set())}
                acc.keyed_results = await heart.facts.fetch_by_entity_keys(
                    candidates, limit=getattr(settings, "keyed_fact_leg_k", 8), **rare_first
                )
        except Exception as exc:
            note_stage_error(acc.stage_errors, acc.stage_error_msgs, "keyed", exc)
            logger.warning("keyed fact leg failed: %s", exc)

        # R3v2: bounded round 2 — one deterministic, zero-LLM iterative hop
        # over round-1 hits' own entity keys (Task 2, docs/superpowers/plans/
        # 2026-07-19-r3v2-iterative-keyed.md). Own try/except (amendment 10)
        # so a round-2 failure can never take round-1's already-populated
        # acc.keyed_results down with it. Gated on acc.keyed_results being
        # non-empty, which also guarantees `vocab`/`candidates` above ran to
        # completion without raising.
        rounds = getattr(settings, "keyed_fact_leg_rounds", 1)
        if rounds >= 2 and acc.keyed_results and "keyed_r2" not in disabled:
            acc.attempted_legs.add("keyed_r2")
            try:
                acc.keyed_r2_ran = True
                r1_ids = [row.id for row in acc.keyed_results]
                key_map = await heart.facts.entity_keys_for_facts(r1_ids)
                r2_keys: list[str] = []
                seen_k = set(candidates)  # MINUS round-1 query keys
                # (1) exact + cheap: the round-1 hits' own entity rows, in
                #     r1 rank order, alphabetical within a fact
                #     (entity_keys_for_facts already sorts alphabetically).
                for rid in r1_ids:
                    for k in key_map.get(rid, []):
                        if k not in seen_k:
                            seen_k.add(k)
                            r2_keys.append(k)
                # (2) spec 2.2 primary definition: vocab keys appearing in
                #     round-1 fact CONTENTS (covers entities mentioned but
                #     not indexed on the hit itself). CRITICAL (devil-P1a,
                #     sharpened by codex r1): extract_entity_candidates'
                #     quoted + capitalized-span legs emit arbitrary
                #     NON-INDEXED spans first, and its own final
                #     out[:max_candidates] slice is span-first — so on a raw
                #     call, >= max_keys junk spans in a fact's content can
                #     exhaust the cap before the vocab leg's real match ever
                #     gets appended far enough forward to survive the slice.
                #     vocab_only=True below skips those spans entirely so
                #     only vocab members are ever collected. Only VOCAB
                #     MEMBERS may enter the round-2 key set.
                max_keys = getattr(settings, "keyed_fact_leg_r2_max_keys", 32)
                for row in acc.keyed_results:
                    if len(r2_keys) >= max_keys:
                        # codex r2: this break always skips at least one
                        # remaining r1 hit's content scan (this row and any
                        # after it in the loop) — "possibly truncated" under
                        # the same accepted convention as the candidate-cap
                        # `>=` check below: an exact fit that happens to
                        # have nothing more to find still reads as capped,
                        # since we stopped looking before finding out. Only
                        # the strict `> max_keys` check after this loop
                        # caught OVERFLOW from step 1 alone; it can't catch
                        # this early-exit, so it's flagged here instead.
                        acc.keyed_r2_truncated = True
                        break
                    # codex r6: extract UNCAPPED (max_candidates=None), then
                    # filter against seen_k FIRST, THEN cap to the remaining
                    # budget — in that order. The r1-era vocab_only fix (r1)
                    # keeps junk spans out, but the extractor's own
                    # max_candidates cap still applies to the RAW (pre-seen_k
                    # -filter) match list; a row whose content mentions
                    # >= max_keys keys that are ALREADY seen (from step 1 or
                    # an earlier row) before a fresh key can fill that cap
                    # with useless already-seen matches, truncating the
                    # fresh key away before this loop's own `k not in
                    # seen_k` filter ever gets a chance to see it. vocab_only
                    # mode is bounded by this row's own content tokens, so
                    # uncapped extraction here is cheap.
                    fresh = [
                        k for k in extract_entity_candidates(
                            row.content, vocab=vocab, max_candidates=None,
                            vocab_only=True,  # codex r1: quoted/cap-span junk
                            # would otherwise exhaust the extractor's internal
                            # cap before its own vocab leg's real match ever
                            # reaches this loop (see keys.py docstring).
                        )
                        if k in vocab and k not in seen_k  # redundant belt (codex r1): cheap, guards any future extractor change
                    ]
                    remaining = max_keys - len(r2_keys)
                    if len(fresh) > remaining:
                        # codex r6: this row alone had more fresh keys than
                        # the remaining budget — some are dropped right here,
                        # possibly with no later row/iteration left to catch
                        # it via the `>=` break above (e.g. this is the last
                        # row in acc.keyed_results). Flag it directly so the
                        # r2 exact-cap truncation semantics hold at this
                        # finer (within-row) granularity too.
                        acc.keyed_r2_truncated = True
                    for k in fresh[:remaining]:
                        seen_k.add(k)
                        r2_keys.append(k)
                if len(r2_keys) > max_keys:
                    acc.keyed_r2_truncated = True
                    r2_keys = r2_keys[:max_keys]
                acc.keyed_r2_keys_examined = len(r2_keys)
                rows2_count = 0
                if r2_keys:
                    max_cand = getattr(settings, "keyed_fact_leg_r2_max_candidates", 256)
                    # codex r5: exclude r1 ids IN THE QUERY, not just after —
                    # derived r2_keys often match the r1 facts' own entity
                    # rows (they seeded those keys), so without this, the
                    # capped LIMIT could fill with r1 rows guaranteed to be
                    # dropped by the Python-side filter below, starving a
                    # fresh hop candidate just beyond the LIMIT of ever
                    # being fetched at all.
                    #
                    # codex r6: widen the exclusion to every fact id ALREADY
                    # known dead at this point in the pipeline — Stage 1's
                    # own fact hits (acc.heart_results, type=="fact"; Stage
                    # 2+/decisions/graph-expanded haven't run yet, this is
                    # Stage 1.6) and the F071 context-exclusion set
                    # (exclude_ids["fact"]) can ALSO fill the capped LIMIT
                    # and die at assembly (round 3/4's filters there only
                    # dedup what got fetched — they can't un-cap a LIMIT
                    # that already excluded a fresh candidate). LATER-leg
                    # duplicates (Stage 2+/decisions/graph-expanded, which
                    # haven't run yet) remain the assembly filter's job —
                    # this fetch can only exclude what's knowable NOW.
                    known_dead_fact_ids = (
                        set(r1_ids)
                        | {hr.id for hr in acc.heart_results if hr.type == "fact"}
                        | {UUID(s) for s in (exclude_ids or {}).get("fact", set())}
                    )
                    rows2 = await heart.facts.fetch_by_entity_keys(
                        r2_keys, limit=max_cand, track=False,
                        exclude_fact_ids=known_dead_fact_ids,
                    )
                    rows2_count = len(rows2)
                    if len(rows2) >= max_cand:
                        acc.keyed_r2_truncated = True
                    # Belt-and-suspenders (codex r5): the SQL fetch above
                    # already excludes r1 ids, so this is expected to drop
                    # 0 rows in normal operation — kept as defense in depth
                    # if that invariant (or a future caller) ever breaks.
                    r1_id_set = set(r1_ids)
                    rows2 = [r for r in rows2 if r.id not in r1_id_set]
                    # codex r3: rank the FULL candidate list here but do NOT
                    # slice to K2 or track_access yet — K2 selection moves to
                    # assembly time (run_recall_pipeline), where the full
                    # existing_ids set across EVERY leg (heart/graph/
                    # decisions/chunks/r1-keyed) is known. Selecting K2 here
                    # let a candidate already surfaced by another leg consume
                    # the only K2 slot and get silently dropped at assembly —
                    # wasting the slot instead of giving it to a fresh hop
                    # candidate ranked just below it.
                    acc.keyed_r2_results = _rank_r2_candidates(rows2, query)
                acc.keyed_r2_candidates = rows2_count
                # Telemetry moved to assembly (run_recall_pipeline): the
                # "selected" count can only be known there, after cross-leg
                # dedup — see the combined keyed_r2 log line there.
            except Exception as exc:
                note_stage_error(acc.stage_errors, acc.stage_error_msgs, "keyed_r2", exc)
                logger.warning("keyed_r2 fact leg failed: %s", exc)

    # ------------------------------------------------------------------
    # Stage 1.7 (F086): exemplar leg - K nearest labeled examples by cosine.
    # Land-dark, flag + classification-shaped-query gated. Gated on the same
    # search_all/"fact" condition as Stage 1.5/1.6 (a memory_types=["episode"]
    # request has no fact-shaped consumer for these hits).
    # ------------------------------------------------------------------
    if (
        getattr(settings, "exemplar_mode_enabled", False)
        and "exemplar" not in disabled
        and (search_all or "fact" in search_types)
        and _is_classification_shaped(query, getattr(settings, "exemplar_max_query_words", 64))
    ):
        try:
            if await heart.facts.has_exemplars():
                acc.exemplar_leg_used = True
                # arch-review M2: exact chunk-leg idiom (retrieval_pipeline.py
                # Stage 1.5's _search_episode_chunks); the process LRU
                # (NOUS_EMBEDDING_CACHE_SIZE) makes the repeat embed free once
                # an earlier leg's embed succeeded. A failed embed is not
                # cached, so fail_fast is what keeps an outage from costing
                # this leg the full budget again.
                embedder = getattr(heart, "_embeddings", None)
                q_vec = (await embed_query(embedder, query, fail_fast=True)) if embedder else None
                if q_vec:
                    # Marked only once BOTH gates pass (a non-empty exemplar
                    # store and a usable query vector); either failing means
                    # no fetch is issued, so the leg was not attempted.
                    acc.attempted_legs.add("exemplar")
                    # Codex r8: exclude the F071 already-in-context fact set from
                    # the fetch so ids the assembly-time F071 filter will drop do
                    # NOT spend the K budget (which would starve fresh
                    # below-LIMIT examples). This is the F071 cross-context set
                    # ONLY — Stage-1-surfaced exemplar ids are deliberately NOT
                    # excluded here (they are re-fetched by the strip-and-refetch
                    # design and land in the examples block).
                    f071_excludes = {UUID(s) for s in (exclude_ids or {}).get("fact", set())}
                    hits = await heart.facts.fetch_exemplars_by_vector(
                        q_vec,
                        limit=getattr(settings, "exemplar_top_k", 25),
                        exclude_fact_ids=f071_excludes or None,
                    )
                    floor = getattr(settings, "exemplar_min_similarity", 0.30)
                    surviving = [h for h in hits if h.similarity >= floor]
                    acc.exemplar_hits = surviving
                    # F091: below-floor hits are dropped here and never reach
                    # assembly, so register+drop them now or they are invisible.
                    for h in hits:
                        if h.similarity < floor:
                            tr.add(h.id, "fact", "exemplar", score=h.similarity,
                                   content=getattr(h, "content", None))
                            tr.drop(h.id, "fact", BELOW_FLOOR,
                                    "exemplar_similarity_floor")
                    if surviving:
                        # Codex r3: retrieval == access. Track recall on the
                        # post-floor survivors (the set that will merge) so
                        # stale_scan does not deactivate an actively-used exemplar
                        # once past stale_scan_age_days. Below-floor hits are
                        # never tracked. Mirrors the keyed_r2 survivors-only,
                        # sync-await precedent (assembly's track_access below).
                        #
                        # Codex r10: the Stage-1-specific strip that used to live
                        # here moved to a UNIVERSAL replace-at-merge at assembly
                        # time (see the exemplar-leg assembly block in
                        # run_recall_pipeline) — an exemplar fact can enter
                        # `results` UNTAGGED from ANY leg (Stage 1, Stage 2b graph
                        # neighbors, spreading/Stage 4), not just Stage 1, so the
                        # de-dup-and-retag has to run once over the fully assembled
                        # `results` list, not per-leg here.
                        await heart.facts.track_access([h.id for h in surviving], _TRACK_ACCESS_AWAITED_RETRY_MS)
        except Exception as exc:
            logger.warning("exemplar leg failed", exc_info=True)
            note_stage_error(acc.stage_errors, acc.stage_error_msgs, "exemplar", exc)

    # The fact rows the keyed legs will serve, so the graph legs below do
    # not serve them again (at a weaker score, with graph provenance) and the
    # keyed hit is not lost as a duplicate at assembly. Round 1 renders whole.
    # Round 2 renders only its top K2: its ranked list is already disjoint from
    # round 1, the Stage-1 facts and the F071 set (the SQL fetch excludes
    # them), so once the graph legs skip this slice, the assembly-time K2 cut
    # selects exactly it. Excluding the whole ranked list would keep the graph
    # legs off rows that never render.
    keyed_ids: set[UUID] = {row.id for row in acc.keyed_results} | {
        row.id for row in acc.keyed_r2_results[: getattr(settings, "keyed_fact_leg_k2", 8)]
    }

    # ------------------------------------------------------------------
    # Stage 2: F022 Phase 2 cross-type graph expansion from Heart seeds
    # ------------------------------------------------------------------
    if (
        heart_types
        # Fire when EITHER fact/episode results OR chunk results are present.
        # Previously required acc.heart_results, which silently blocked Path A
        # (Stage 2b) chunk-seed expansion on chunk-only retrieval (no fact/episode
        # hit) — the line-403 gap. Stage 2's decision loop no-ops on empty
        # heart_results; Stage 2b stays gated on heart_graph_all_types_enabled.
        and (acc.heart_results or acc.chunk_results)
        and settings.graph_recall_enabled
        and settings.cross_type_linking_enabled
    ):
        # Stage 2 attempted only when a seed will actually enter the loop
        # below. The outer block also fires on chunk-only retrieval (via
        # acc.chunk_results, for Stage 2b's benefit), where this loop makes
        # no neighbour query at all — marking there would report
        # heart_graph as attempted-and-silent on every chunk-only qrel,
        # which is the false attribution this instrumentation exists to
        # prevent.
        if any(hr.type in ("fact", "episode") for hr in acc.heart_results[:3]):
            acc.attempted_legs.add("heart_graph")
        seen_graph: dict[UUID, "NeighborResult"] = {}
        # Recall quality B: one gate per recall, so the query is embedded at most once.
        dec_gate = (
            _LinkedDecisionGate(brain, query, settings, acc)
            if getattr(settings, "recall_deep_linked_decision_relevance_enabled", False)
            else None
        )
        for hr in acc.heart_results[:3]:
            if hr.type in ("fact", "episode"):
                try:
                    # F070 fix: push the decision filter into SQL so
                    # ``LIMIT 2`` returns 2 decisions, not 2 of (decisions
                    # + chunks + facts + ...) which the Python filter
                    # below would then mostly discard. With F070 adding
                    # ~37K chunk→fact summarized_by edges, the un-filtered
                    # union frequently returned 2 chunks → 0 decisions →
                    # silent decision-expansion loss.
                    neighbors = await brain.neighbors(
                        hr.id,
                        node_type=hr.type,
                        limit=2,
                        neighbor_type="decision",
                    )
                    # Recall quality B: gate BEFORE the best-path comparison below.
                    dec_cos: dict[UUID, float | None] = {}
                    dec_drop: set[UUID] = set()
                    if dec_gate is not None:
                        dec_cos, dec_drop = await dec_gate.apply(hr.id, hr.type, neighbors)
                    for n in neighbors:
                        if n.node_type != "decision":
                            continue
                        # F091: every field below already exists on the
                        # NeighborResult at this point — pure capture, no query.
                        if n.id in dec_cos:
                            n_gate = getattr(n, "query_gate_factor", None)
                            # A decision without an embedding shows as factor 1.0 with no cosine.
                            gate_fields: dict[str, Any] = {
                                "query_gate_factor": n_gate,
                                "query_cosine": dec_cos[n.id],
                                "query_gate_dropped": n.id in dec_drop,
                            }
                            path_strength = 0.0 if n.id in dec_drop else (
                                (hr.score or 0.0) * (n.edge_weight or 0.0)
                                * (n_gate if n_gate is not None else 1.0)
                            )
                        else:
                            gate_fields = {}
                            path_strength = (hr.score or 0.0) * (n.edge_weight or 0.0)
                        tr.expansion(
                            seed_id=hr.id, seed_type=hr.type, seed_score=hr.score,
                            neighbor_id=n.id, neighbor_type=n.node_type,
                            stage="stage2_heart_graph", hop=1,
                            edge_relation=n.edge_relation,
                            edge_weight=n.edge_weight,
                            extraction_method=getattr(n, "extraction_method", None),
                            path_strength=path_strength,
                            **gate_fields,
                        )
                        if n.id in dec_drop:
                            # Below the hard cutoff: registered and dropped so the
                            # trace says why; never appended, never replaces a path.
                            n.seed_score = hr.score
                            tr.add(n.id, "decision", "heart_graph",
                                   score=_score_memory_neighbor(n, settings), content=n.description)
                            tr.drop(n.id, "decision", BELOW_FLOOR, "linked_decision_min_similarity")
                            acc.linked_decisions_dropped.add(n.id)
                            continue
                        prev = seen_graph.get(n.id)
                        if prev is n:
                            # Aliasing guard: the same object reached again
                            # (shared instances from mocks) must not have
                            # its stored seed_score overwritten below.
                            continue
                        # Plan 1.2: thread the seed's retrieval score
                        # (nullable — None stays None so the scorer's
                        # legacy fallback fires; never coerce to 0.0).
                        n.seed_score = hr.score
                        if prev is not None:
                            # Best-composed-path replacement (same rule as
                            # Stage 2b :578-596) is part of the seed-score
                            # mechanism — flag-gated so flag-off dedup
                            # stays first-seed-wins, byte-identical to the
                            # pre-plan-1.2 behavior. Recall quality B also
                            # compares: its factor differs per seed.
                            if (
                                (getattr(settings, "graph_neighbor_seed_score_enabled", False) or dec_gate is not None)
                                and _score_memory_neighbor(n, settings)
                                > _score_memory_neighbor(prev, settings)
                            ):
                                prev.seed_score = n.seed_score
                                prev.edge_weight = n.edge_weight
                                prev.edge_relation = n.edge_relation
                                prev.extraction_method = n.extraction_method
                                if dec_gate is not None:
                                    prev.query_gate_factor = getattr(n, "query_gate_factor", None)
                            continue
                        acc.heart_graph_decisions.append(n)
                        seen_graph[n.id] = n
                except Exception as exc:
                    # 3a: log (was silent) so a graph-expansion outage is
                    # diagnosable, not just counted. Still non-fatal.
                    logger.warning("Stage 2 heart-graph neighbor expansion failed", exc_info=True)
                    note_stage_error(acc.stage_errors, acc.stage_error_msgs, "heart_graph_neighbors", exc)

        # ------------------------------------------------------------------
        # Stage 2b (Path A): non-decision graph neighbors from Heart seeds.
        # Path-A activates F022 cross-type / F040 / F070 edges that today
        # have no consumer beyond adjacency_boost. Each fact/episode/chunk
        # seed fans out one ``brain.neighbors`` call per target neighbor
        # type so a small ``LIMIT`` returns N rows of THAT type, not N
        # rows that the dedup below would mostly throw away. Mirrors the
        # Stage 2 SQL-pushdown fix (F070 review round 6) one floor up.
        # Flag-gated so prod retrieval shape is unchanged by default.
        # ------------------------------------------------------------------
        if settings.heart_graph_all_types_enabled:
            mem_limit = max(1, int(settings.heart_graph_neighbors_per_seed))
            seen_mem: dict[UUID, "NeighborResult"] = {}
            heart_ids: set[UUID] = {hr.id for hr in acc.heart_results}
            # acc.chunk_results carries (id, content, score, episode_id) per
            # _search_episode_chunks at line 825. Use star-unpack so future
            # tuple shape changes don't crash this hot loop.
            chunk_ids: set[UUID] = {item[0] for item in acc.chunk_results}
            # Heart seeds: top-K fact/episode results.
            # (id, node_type, seed_score) — seed_score threads the seed's own
            # retrieval score to its neighbors for the seed-score scoring fix.
            # Keep it NULLABLE: a None score must stay None so the consumer's
            # `seed_score is not None` guard routes it to the legacy fallback
            # (NOT coerce to 0.0, which would pass the guard and score the
            # neighbor 0.0 — silently sinking it).
            mem_seeds: list[tuple[UUID, str, float | None]] = [
                (hr.id, hr.type, hr.score) for hr in acc.heart_results[:3]
                if hr.type in ("fact", "episode")
            ]
            # Chunk seeds: top-K F067 chunk-recall results (when present).
            # Chunks have rich same-episode neighborhoods via F070.
            # chunk_results items are (id, content, score, episode_id).
            mem_seeds.extend(
                (item[0], "chunk",
                 float(item[2]) if len(item) > 2 and item[2] is not None else None)
                for item in acc.chunk_results[:3]
            )
            # Stage 2b (Path A) attempted only once usable seeds exist. An
            # explicit procedure/censor scope reaches here with a non-empty
            # acc.heart_results but produces NO seeds — Path A accepts only
            # fact/episode rows and chunks — so no brain.neighbors call is
            # made and the leg must not be reported as attempted-and-silent.
            if mem_seeds:
                acc.attempted_legs.add("heart_graph_memory")
            # Per-type fan-out — one ``LIMIT`` window per neighbor type so
            # chunks don't crowd facts/episodes (or vice versa) out of a
            # single small union limit. Order is irrelevant; the global
            # rerank handles final ordering.
            mem_neighbor_types = ("fact", "episode", "chunk", "procedure")
            # F106: one gate per recall, so the query is embedded at most once.
            assoc_gate = (
                _PathAAssociativeGate(brain, query, settings, acc)
                if getattr(settings, "graph_associative_query_gate_enabled", False)
                else None
            )
            for seed_id, seed_type, seed_score in mem_seeds:
                for nbr_type in mem_neighbor_types:
                    try:
                        mem_neighbors = await brain.neighbors(
                            seed_id,
                            node_type=seed_type,
                            limit=mem_limit,
                            neighbor_type=nbr_type,
                        )
                    except Exception as exc:
                        # Mirror chunk-recall (Stage 1.5) pattern: log + count.
                        # ``stage_errors`` is discarded by prod callers
                        # (recall_deep tool), so the log is the operator's
                        # only signal that Path A is broken in prod.
                        logger.warning(
                            "Path A: heart_graph_memory_neighbors brain.neighbors "
                            "failed for agent=%s seed=%s seed_type=%s nbr_type=%s "
                            "(non-fatal, this fan-out path contributes nothing this turn)",
                            brain.agent_id, seed_id, seed_type, nbr_type,
                            exc_info=True,
                        )
                        note_stage_error(
                            acc.stage_errors,
                            acc.stage_error_msgs,
                            "heart_graph_memory_neighbors",
                            exc,
                        )
                        continue
                    # F106: gate the batch's associative neighbours BEFORE the
                    # best-path comparison below, so it compares gated scores.
                    gate_cos: dict[UUID, float | None] = {}
                    gate_drop: set[UUID] = set()
                    if assoc_gate is not None:
                        gate_cos, gate_drop = await assoc_gate.apply(seed_id, seed_type, mem_neighbors)
                    for n in mem_neighbors:
                        # Decision neighbors are handled by Stage 2 above; even
                        # though we passed neighbor_type=nbr_type (non-decision),
                        # keep the guard for defense against future filter drift.
                        if n.node_type == "decision":
                            continue
                        # F106: a gated path's strength includes its factor and a
                        # dropped path's is 0, so the trace's won_best_path agrees
                        # with the path kept below. Ungated: exactly today's value.
                        path_strength = (seed_score or 0.0) * (n.edge_weight or 0.0)
                        n_gate = getattr(n, "query_gate_factor", None)
                        if n.id in gate_drop:
                            path_strength = 0.0
                        elif n_gate is not None:
                            path_strength *= n_gate
                        tr.expansion(
                            seed_id=seed_id, seed_type=seed_type,
                            seed_score=seed_score,
                            neighbor_id=n.id, neighbor_type=n.node_type,
                            stage="stage2b_heart_graph_memory", hop=1,
                            edge_relation=n.edge_relation,
                            edge_weight=n.edge_weight,
                            extraction_method=getattr(n, "extraction_method", None),
                            path_strength=path_strength,
                            query_gate_factor=n_gate,
                            query_cosine=gate_cos.get(n.id),
                            query_gate_dropped=n.id in gate_drop,
                        )
                        if n.id in gate_drop:
                            # Dropped by the gate: traced above, with its factor,
                            # so the logs can measure the gate; never appended,
                            # and never allowed to replace a stored path.
                            continue
                        if n.id in seen_mem:
                            # Reached from multiple seeds: keep the PATH (seed + edge)
                            # with the highest COMPOSED score, not just the strongest
                            # seed. First-seed-wins could permanently under-score a
                            # neighbor a later, higher-scored seed also reaches. But
                            # updating seed_score alone while keeping the first path's
                            # edge_weight/extraction_method would score a path that
                            # does not exist (a later strong seed through a weak edge
                            # combined with the first path's strong edge). Compare the
                            # full composed score and replace the stored neighbor's
                            # path metadata when the later path genuinely wins.
                            prev = seen_mem[n.id]
                            n.seed_score = seed_score
                            if _score_memory_neighbor(n, settings) > _score_memory_neighbor(prev, settings):
                                prev.seed_score = n.seed_score
                                prev.edge_weight = n.edge_weight
                                prev.edge_relation = n.edge_relation
                                prev.extraction_method = n.extraction_method
                                prev.query_gate_factor = getattr(n, "query_gate_factor", None)
                            continue
                        # Skip duplicates against existing candidate pool. Track
                        # duplicates as a separate counter so eval can distinguish
                        # "graph found nothing new" from "graph corroborated a
                        # direct hit" — the latter is signal, not noise.
                        if n.id in heart_ids or n.id in chunk_ids or n.id in keyed_ids:
                            acc.stage_errors["heart_graph_memory_duplicates"] = (
                                acc.stage_errors.get(
                                    "heart_graph_memory_duplicates", 0,
                                ) + 1
                            )
                            continue
                        # Carry the seed's retrieval score for the seed-score fix.
                        n.seed_score = seed_score
                        acc.heart_graph_memory_neighbors.append(n)
                        seen_mem[n.id] = n

    # ------------------------------------------------------------------
    # Stage 3+4: Brain decisions + graph expansion
    # ------------------------------------------------------------------
    decision_results: list["DecisionSummary"] = []
    graph_expanded: list["NeighborResult"] = []

    if search_all or "decision" in search_types:
        acc.attempted_legs.add("brain")
        try:
            decision_results = await brain.query(
                query,
                limit=limit,
                stage_errors=acc.stage_errors,
                stage_error_msgs=acc.stage_error_msgs,
            )
        except Exception as exc:
            # Unguarded, a DB error here discarded every leg already fetched
            # and recall_deep returned a tool error. Fail open like the siblings.
            # Keyed "brain" so the error lands on the brain leg itself.
            logger.warning("Stage 3 brain.query failed; no decisions this call", exc_info=True)
            note_stage_error(acc.stage_errors, acc.stage_error_msgs, "brain", exc)
            decision_results = []

    # F022 extension (2026-07-11): heart FACT seeds for spreading. Top-3
    # fact results with their RRF scores — same seed shape as decision
    # seeds (coherent normalizer) and same cap as Path A's heart seeds.
    # Spreading fires on decision-less corpora and leverages the
    # fact/chunk graph instead of decisions only. Default behavior per
    # owner directive (MAB paired A/B: 0 memory regressions). Deliberately
    # OUTSIDE the decision-search gate (codex P2 round 4, PR #556) so
    # Heart-only scopes (memory_types=["fact"]) can seed spreading too.
    heart_fact_seeds: list[tuple[UUID, str, float]] = [
        (hr.id, "fact", float(hr.score))
        for hr in acc.heart_results
        if hr.type == "fact" and hr.score is not None
    ][:3]

    # F022: graph expansion — expand top decisions (heart seeds also
    # fire spreading even with zero decision hits / no decision scope).
    # Not run when graph_expanded is disabled: its rows are its only output
    # (with spreading_rescore_existing_enabled, also that rescore).
    if (
        settings.graph_recall_enabled
        and (decision_results or heart_fact_seeds)
        and "graph_expanded" not in disabled
    ):
        seen_ids: set[UUID] = {d.id for d in decision_results}
        # Rows earlier legs already serve. Spreading excludes (or rescores)
        # them; the 1-hop fallback skips them.
        candidate_ids: set[UUID] = (
            {hr.id for hr in acc.heart_results}
            | {item[0] for item in acc.chunk_results}
            | {n.id for n in acc.heart_graph_decisions}
            | {n.id for n in acc.heart_graph_memory_neighbors}
            | keyed_ids
            # a linked decision B cut stays cut here; a direct Brain hit is served by Stage 3 regardless
            | acc.linked_decisions_dropped
        )

        # F022 Phase 4: density-gated spreading activation
        use_spreading = False
        mode = str(settings.spreading_activation_enabled).lower()
        if mode == "true":
            # Forced on — no need to pay the density aggregate query.
            use_spreading = True
        elif mode != "false":
            # auto — density-gated, TTL-cached per Brain instance.
            try:
                from nous.brain.spreading_activation import (
                    compute_graph_density,
                    should_use_spreading_activation,
                )

                now_ts = time.monotonic()
                cached = _density_gate_cache.get(brain)
                if (
                    cached is not None
                    and now_ts - cached[1] < _DENSITY_GATE_TTL_SECONDS
                ):
                    density = cached[0]
                else:
                    async with brain.db.session() as sa_session:
                        density = await compute_graph_density(
                            sa_session, brain.agent_id
                        )
                    _density_gate_cache[brain] = (density, now_ts)
                use_spreading = should_use_spreading_activation(
                    settings, density
                )
            except Exception as exc:
                logger.warning("Density check failed, using 1-hop", exc_info=True)
                note_stage_error(acc.stage_errors, acc.stage_error_msgs, "spreading_density_check", exc)

        if use_spreading:
            rescore_on = bool(getattr(settings, "spreading_rescore_existing_enabled", False))
            rescore_out: dict[UUID, float] = {}
            try:
                from nous.brain.schemas import NeighborResult
                from nous.brain.spreading_activation import (
                    spreading_activation_search,
                )

                async with brain.db.session() as sa_session:
                    seeds = [
                        (d.id, "decision", d.score or 0.5)
                        for d in decision_results[: settings.graph_recall_max_expand]
                    ] + heart_fact_seeds
                    # Spreading branch taken AND it has something to spread
                    # from. ``spreading_activation_search`` returns
                    # immediately on empty seeds without issuing its CTE
                    # (spreading_activation.py:111-112) — reachable with
                    # graph_recall_max_expand=0 and no heart fact seeds — so
                    # marking at the branch would claim a query that never
                    # ran. Rows from here are labelled "spreading_activation"
                    # regardless of stage_origin.
                    if seeds:
                        acc.attempted_legs.add("spreading_activation")
                    # Heart-seeded spreading re-reaches existing heart/
                    # chunk/keyed candidates AND prior graph-stage outputs
                    # (Stage 2 decisions, Path A neighbors) constantly —
                    # exclude all of them (candidate_ids, above) so the
                    # same item never ranks twice (codex P2, PR #556: in
                    # the decision-less path seen_ids starts empty, so
                    # graph-stage ids must be excluded here too).
                    seed_ids = {s[0] for s in seeds}
                    # Known duplicates are excluded INSIDE the CTE's
                    # final SELECT (before its LIMIT) so they never
                    # consume the result window (codex P2 round 2,
                    # PR #556). The python-side guards below stay as a
                    # belt for callers/mocks that ignore exclude_ids.
                    # `winning_seed` maps each activated node to the seed its
                    # winning path started from, for F091 attribution only.
                    winning_seed: dict[UUID, UUID] = {}
                    # F105 Task 8: with the rescore on, the candidates are
                    # rescore ids instead of excluded ones. The CTE still keeps
                    # them out of its window and returns their activation.
                    if rescore_on:
                        search_kwargs: dict[str, Any] = {
                            "exclude_ids": seed_ids | seen_ids,
                            "rescore_ids": candidate_ids - seed_ids,
                            "rescore_out": rescore_out,
                        }
                    else:
                        search_kwargs = {"exclude_ids": seed_ids | seen_ids | candidate_ids}
                    activated = await spreading_activation_search(
                        sa_session, brain.agent_id, seeds, settings,
                        limit=_SPREADING_OVERFETCH_LIMIT,
                        seed_out=winning_seed,
                        **search_kwargs,
                    )
                    seed_by_id = {str(s[0]): s for s in seeds}
                    # F105 Task 5: the query gate rescales `activated` before
                    # the floor and the cap below, so both see the gated value.
                    # The raw value stays as the expansion's path_strength.
                    raw_activation: dict[tuple[UUID, str], float] = {}
                    if getattr(settings, "spreading_query_gate_enabled", False) and activated:
                        raw_activation = {(r[0], r[1]): r[2] for r in activated}
                        activated = await _query_gate(
                            sa_session, brain, query, settings, activated,
                            winning_seed, seed_by_id, acc,
                        )
                    # A4: the floor was a bare `0.1` literal here and in the
                    # F091 mirror below. Both now read the setting so a
                    # relative-floor experiment is a config arm; the default
                    # reproduces the literal exactly.
                    _floor = float(
                        getattr(settings, "spreading_activation_floor", 0.1)
                    )
                    # Review B-7: with the gate as ordering only, the floor
                    # reads the RAW activation; the gated value still orders
                    # the rows for the cap and stays their score. Off, the map
                    # is empty and the floor sees the gated value as before.
                    floor_on: dict[tuple[UUID, str], float] = (
                        raw_activation
                        if getattr(settings, "spreading_query_gate_order_only", False)
                        else {}
                    )
                    hits = [
                        (nid, ntype, activation, depth)
                        for nid, ntype, activation, depth in activated
                        if nid not in seed_ids
                        and nid not in seen_ids
                        and nid not in candidate_ids
                        and floor_on.get((nid, ntype), activation) > _floor
                    ]
                    # F105: the gate left no hit where the raw rows had some.
                    # That is a relevance verdict, not a resolution failure, so
                    # the 1-hop fallback below must not re-add the same rows
                    # ungated. A gate that skipped or failed changed nothing,
                    # so this stays False for it.
                    gate_pruned_all = not hits and any(
                        raw > _floor
                        for (nid, _t), raw in raw_activation.items()
                        if nid not in seed_ids
                        and nid not in seen_ids
                        and nid not in candidate_ids
                    )
                    # Resolve real content + created_at (shared with
                    # brain._neighbors). Ids the resolver omits —
                    # inactive facts/procedures, missing rows — are
                    # DROPPED rather than surfaced as "[<ntype>] <uuid>"
                    # placeholders that ship no information to the LLM
                    # yet consume ranking slots.
                    ids_by_type: dict[str, list[UUID]] = {}
                    for nid, ntype, _activation, _depth in hits:
                        ids_by_type.setdefault(ntype, []).append(nid)
                    descriptions = (
                        await brain._resolve_node_descriptions(
                            sa_session, ids_by_type
                        )
                        if ids_by_type
                        else {}
                    )
                    # F091: the activation floor drops nodes BEFORE `hits` is
                    # built, and the two gates below drop more. Register and
                    # attribute all three, or a spreading run reports only what
                    # survived and looks like it activated nothing else.
                    for _nid, _ntype, _act, _d in activated:
                        _act = floor_on.get((_nid, _ntype), _act)
                        if _act <= _floor and _nid not in seed_ids and _nid not in seen_ids:
                            tr.add(_nid, _ntype, "spreading_activation", score=_act)
                            tr.drop(_nid, _ntype, BELOW_FLOOR, "spreading_activation_floor")

                    n_appended = 0
                    for nid, ntype, activation, depth in hits:
                        if n_appended >= _SPREADING_RESULT_CAP:
                            # Attribute the rest of the window rather than
                            # breaking — a cap that silently truncates is the
                            # thing this feature exists to make visible.
                            tr.add(nid, ntype, "spreading_activation", score=activation)
                            tr.drop(nid, ntype, SLICED_OFF, "spreading_result_cap")
                            continue
                        resolved = descriptions.get(nid)
                        if resolved is None or not resolved[0]:
                            # Inactive / missing / foreign row — the resolver
                            # omitted it, so it ships no content.
                            tr.add(nid, ntype, "spreading_activation", score=activation)
                            tr.drop(nid, ntype, FILTER_DROPPED,
                                    "spreading_content_unresolved")
                            continue
                        desc, created = resolved
                        graph_expanded.append(
                            NeighborResult(
                                id=nid,
                                node_type=ntype,
                                description=desc,
                                edge_relation="spreading_activation",
                                edge_weight=activation,
                                created_at=created or datetime.now(UTC),
                            )
                        )
                        # F091: the seed is the one the WINNING path started
                        # from (the path whose activation this row carries),
                        # reported by the CTE through `seed_out`. Other seeds
                        # may reach the node more weakly; MAX keeps only the
                        # best path. Before this, every spreading row was
                        # recorded under seeds[0] with seed_type="multi", and
                        # the dashboard rooted them all under that one seed.
                        # The "multi" placeholder stays as the fallback for a
                        # search that does not report seeds (mocks, old code).
                        #
                        # A8: `hop` is now the REAL depth of the winning path,
                        # reported by the CTE. It was hardcoded 2 here, which
                        # made every spreading expansion in prod telemetry look
                        # two-hop and left the depth-1 vs depth-2 split — the
                        # split the whole depth question turns on — answerable
                        # only by running a max_depth=1 arm.
                        _origin = seed_by_id.get(str(winning_seed.get(nid)))
                        tr.expansion(
                            seed_id=_origin[0] if _origin else (seeds[0][0] if seeds else nid),
                            seed_type=_origin[1] if _origin else "multi",
                            seed_score=_origin[2] if _origin else None,
                            neighbor_id=nid, neighbor_type=ntype,
                            stage="stage4_spreading_activation", hop=depth,
                            edge_relation="spreading_activation",
                            edge_weight=activation,
                            path_strength=raw_activation.get((nid, ntype), activation),
                        )
                        seen_ids.add(nid)
                        n_appended += 1
                if n_appended > 0:
                    acc.spreading_activation_used = True
                elif gate_pruned_all:
                    # F105: the query gate pruned every row. Spreading stays
                    # the mechanism and returns nothing; no 1-hop fallback.
                    logger.debug(
                        "Spreading query gate pruned every row (%d activated); no 1-hop fallback",
                        len(raw_activation),
                    )
                else:
                    # Every activated node was dropped by resolution
                    # (inactive/foreign/dangling). Fall back to 1-hop
                    # rather than shipping an empty graph expansion.
                    logger.debug(
                        "Spreading resolved 0 of %d hits; using 1-hop",
                        len(hits),
                    )
                    use_spreading = False
                # F105 Task 8: only from a run spreading stays the mechanism
                # of; the fallback abandons it. Seeds are left out again for
                # a search that ignores rescore_ids (mocks).
                if rescore_on and use_spreading:
                    acc.spreading_rescore = {
                        nid: a for nid, a in rescore_out.items() if nid not in seed_ids
                    }
            except Exception as exc:
                logger.warning("Spreading activation failed, falling back to 1-hop", exc_info=True)
                note_stage_error(acc.stage_errors, acc.stage_error_msgs, "spreading_activation", exc)
                use_spreading = False

        if not use_spreading:
            # Fall back to 1-hop expansion.
            #
            # Marked only when a decision will actually be expanded. This
            # branch is reachable via heart_fact_seeds alone (fact-only
            # retrieval with spreading off), where decision_results is empty
            # and the loop below issues no neighbour query — reporting the
            # legs there would claim the fallback ran when it did not. The
            # `score is None` skip inside the loop is mirrored here for the
            # same reason.
            #
            # When it DOES run it emits decision rows tagged brain_graph AND
            # non-decision neighbours tagged heart_graph_memory; which of the
            # two branches executes is a runtime decision no config flag can
            # predict.
            if any(
                d.score is not None
                for d in decision_results[: settings.graph_recall_max_expand]
            ):
                acc.attempted_legs.add("brain_graph")
                acc.attempted_legs.add("heart_graph_memory")
            # A neighbour an earlier leg already serves is skipped, not
            # appended again. Seeded here only: the spreading branch passes
            # seen_ids to the CTE as exclude_ids, where candidate_ids would
            # override the rescore that branch gives them.
            seen_ids |= candidate_ids
            seen_hop: dict[UUID, "NeighborResult"] = {}
            for dec in decision_results[: settings.graph_recall_max_expand]:
                if dec.score is None:
                    continue
                try:
                    neighbors = await brain.neighbors(
                        dec.id,
                        node_type="decision",
                        limit=settings.graph_recall_max_neighbors,
                    )
                    for n in neighbors:
                        prev = seen_hop.get(n.id)
                        # F091: capture BEFORE the dedup guards below, so an
                        # edge that loses best-path is still visible as an
                        # edge that was traversed.
                        tr.expansion(
                            seed_id=dec.id, seed_type="decision",
                            seed_score=dec.score,
                            neighbor_id=n.id, neighbor_type=n.node_type,
                            stage="stage4_decision_1hop", hop=1,
                            edge_relation=n.edge_relation,
                            edge_weight=n.edge_weight,
                            extraction_method=getattr(n, "extraction_method", None),
                            path_strength=(dec.score or 0.0) * (n.edge_weight or 0.0),
                        )
                        if prev is n:
                            # Aliasing guard — see Stage 2.
                            continue
                        # Plan 1.2: thread the expanding decision's score
                        # (guaranteed non-None here by the guard above).
                        n.seed_score = dec.score
                        if n.id in seen_ids:
                            # prev is None when the id is a seed decision, a
                            # spreading leftover or an earlier leg's row —
                            # skip without compare.
                            if (
                                prev is not None
                                and getattr(settings, "graph_neighbor_seed_score_enabled", False)
                                and _score_memory_neighbor(n, settings)
                                > _score_memory_neighbor(prev, settings)
                            ):
                                prev.seed_score = n.seed_score
                                prev.edge_weight = n.edge_weight
                                prev.edge_relation = n.edge_relation
                                prev.extraction_method = n.extraction_method
                            continue
                        graph_expanded.append(n)
                        seen_hop[n.id] = n
                        seen_ids.add(n.id)
                except Exception as exc:
                    logger.warning("Graph expansion failed for decision %s", dec.id, exc_info=True)
                    note_stage_error(acc.stage_errors, acc.stage_error_msgs, "decision_neighbors", exc)

        if graph_expanded:
            acc.graph_expansion_used = True

    acc.decision_results = decision_results
    acc.graph_expanded = graph_expanded

    # ------------------------------------------------------------------
    # Stage 5: F022 Phase 3 contradiction detection
    # ------------------------------------------------------------------
    if settings.graph_recall_enabled and settings.contradiction_detection:
        try:
            # Every served fact and decision, on every scope, so any two that
            # contradict pair up (fact-to-fact edges reach the recency
            # resolver's strong branch). Keyed round 2 contributes only the
            # slice that renders (keyed_ids).
            all_nodes: set[tuple[UUID, str]] = (
                {(d.id, "decision") for d in decision_results}
                | {(n.id, n.node_type) for n in graph_expanded}
                | {(hr.id, "fact") for hr in acc.heart_results if hr.type == "fact"}
                | {(i, "fact") for i in keyed_ids}
                | {(n.id, n.node_type) for n in acc.heart_graph_decisions}
                | {(n.id, n.node_type) for n in acc.heart_graph_memory_neighbors}
            )

            veto = getattr(settings, "graph_contradiction_veto_enabled", False) is True
            # with the veto one served end can warn on its own
            if len({i for i, _t in all_nodes}) >= (1 if veto else 2):
                acc.contradiction_checks_ran = True
                async with brain.db.session() as cs:
                    cr = await cs.execute(_contradiction_select(brain.agent_id, all_nodes, veto=veto))
                    for c in cr.scalars().all():
                        acc.contradictions.append(
                            (c.source_id, c.source_type, c.target_id, c.target_type)
                        )
        except Exception as exc:
            # 3a: log (was silent) so a contradiction-query outage is
            # diagnosable, not just counted. Still non-fatal.
            logger.warning("Stage 5 contradiction detection failed", exc_info=True)
            note_stage_error(acc.stage_errors, acc.stage_error_msgs, "contradiction_query", exc)

    return acc


# ---------------------------------------------------------------------------
# Accumulator -> PipelineResult conversion
# ---------------------------------------------------------------------------


def _apply_spreading_budget(
    results: list[PipelineResult], settings: "Settings", tr: Any
) -> list[PipelineResult]:
    """F105 Task 6: bound the spreading activation rows in the merged list.

    Stage 4's ``_SPREADING_RESULT_CAP`` acts before the merge, and
    ``recall_deep`` delivers the whole merged list (no ``[:limit]`` slice,
    exempt from SmartCompress), so this is where the number of spreading rows
    that reach the prompt can be bounded. Off (the default) returns ``results``
    itself.

    (1) With ``spreading_budget_cutline_rank`` k > 0, the cutline is the k-th
    best non-spreading score (none when there are fewer than k such rows), and
    a spreading row strictly below it is dropped. (2) Of the rest, the
    ``spreading_budget_max_rows`` best by score are kept; the stable sort keeps
    the earlier row on a tie. Every dropped row is recorded as
    ``BUDGET_TRUNCATED``. Non-spreading rows and the relative order of the
    survivors are untouched.
    """
    if not getattr(settings, "spreading_budget_enabled", False):
        return results
    max_rows = int(getattr(settings, "spreading_budget_max_rows", 5))
    cutline_rank = int(getattr(settings, "spreading_budget_cutline_rank", 0))
    sa_idx = [i for i, r in enumerate(results) if r.source == "spreading_activation"]
    if cutline_rank > 0:
        non_sa = sorted(
            (r.score or 0.0 for r in results if r.source != "spreading_activation"),
            reverse=True,
        )
        if len(non_sa) >= cutline_rank:
            cutline = non_sa[cutline_rank - 1]
            sa_idx = [i for i in sa_idx if (results[i].score or 0.0) >= cutline]
    keep = set(
        sorted(sa_idx, key=lambda i: results[i].score or 0.0, reverse=True)[:max_rows]
    )
    out: list[PipelineResult] = []
    for i, r in enumerate(results):
        if r.source == "spreading_activation" and i not in keep:
            tr.drop(r.id, r.type, BUDGET_TRUNCATED, "spreading_budget")
        else:
            out.append(r)
    return out


# recall_deep_decision_grouping vetoes. An F099 arrival ("F099 arrival N on '<intent[:120]>': <decision>",
# brain/continuation.py) is parsed once: its arrival number and a leading "Goal G-x, session N:" counter are dropped,
# then the task text and the decision must be the same (and, when the task may be cut at 120 characters, the same
# recorded root intention). Any other decision keeps the vetoes: only a leading "session N:" / goal-session counter and
# a tick header's timestamp (at the start, or after "tick") are dropped; every other number, date, month, clock time,
# goal or feature id, count, comparison operator and action (with the asset it acts on) must match. No code records a
# spot price, so none is stripped. Prod 2026-12-13: 650 of 654 same-outcome pairs at cosine >= 0.90 were split, mostly
# by F099 arrival and session counters.
_F099 = re.compile(r"F099 arrival \d+ on '(.*)': (\w+)", re.S)
_F099_INTENT_CHARS = 120  # continuation.py records intent[:120]
_GOAL_SESSION = re.compile(r"^(\W*(?:Goal G-\d+, )?session )#?\d+:", re.I)
_TICK_TIME = re.compile(
    r"(?:^\W*|\btick\s+)(?:\d{4}-\d\d-\d\d[T ])?\d\d?:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d|\s?UTC)?", re.I
)
_NUMBER = re.compile(r"(?<![\w.])[-−]?\d+(?:[.,]\d+)*|\d+(?:[.,]\d+)*")
_NEGATION = re.compile(r"\b(?:not|never|no|nor|cannot|without)\b|n['’]t\b", re.I)
_ACTION = re.compile(
    r"\b(?:(hold|buy|sell|exit|enter|trim|short|clos|start|stop|paus|resum|enabl|disabl|open|approv|reject|accept"
    r"|declin|remov|rais|increas|decreas|allow|block|deploy|revert|launch|cancel|delet)\w*|(add)(?:s|ed|ing)?)\b",
    re.I,
)
_COMPARE = re.compile(r"\b(above|below|over|under|greater|less|higher|lower|exceed)s?\b|([<>]=?|[≤≥])", re.I)
_MONTH = re.compile(
    r"\b(Jan|January|Feb|February|Mar|March|Apr|April|May|June?|July?|Aug|August|Sept?|September|Oct|October|Nov"
    r"|November|Dec|December)\b"
)
_TICKER = re.compile(r"\b[A-Z]{2,6}\b")
_HISTORY_QUERY = re.compile(r"\b(?:history|historical|timeline|over time|every time|each time|how often)\b", re.I)


def _numbers(desc: str) -> list[str]:
    return sorted(n.replace(",", "").replace("−", "-") for n in _NUMBER.findall(desc))


def _terms(desc: str) -> set:
    """Comparison words and operators, months, and each action with its asset: the first ticker after it (before the
    next action), else the last one before it, so "buy SOL sell ETH" differs from "buy ETH sell SOL"."""
    out: set = {(m.group(1) or m.group(2)).lower() for m in _COMPARE.finditer(desc)}
    out |= {("month", m.group(1)[:3]) for m in _MONTH.finditer(desc)}
    acts = list(_ACTION.finditer(desc))
    tickers = [
        (m.start(), m.group(0))
        for m in _TICKER.finditer(desc)
        if not _ACTION.fullmatch(m.group(0)) and not _MONTH.fullmatch(m.group(0))
    ]
    for i, a in enumerate(acts):
        stop = acts[i + 1].start() if i + 1 < len(acts) else len(desc)
        after = [t for p, t in tickers if a.end() <= p < stop]
        before = [t for p, t in tickers if p < a.start()]
        out.add(((a.group(1) or a.group(2)).lower(), after[0] if after else before[-1] if before else ""))
    return out


def _negations(desc: str) -> list[str]:
    return sorted(m.lower().replace("’", "'") for m in _NEGATION.findall(desc))


def _may_group(a_desc: str, b_desc: str, a_root: str | None = None, b_root: str | None = None) -> bool:
    """A restatement, not a changed term or a reversal (see the vetoes above). ``a_root``/``b_root``: the F099 root
    intention each decision recorded (its ``context``), needed when an F099 task may be cut."""
    fa, fb = _F099.fullmatch(a_desc.strip()), _F099.fullmatch(b_desc.strip())
    if fa or fb:
        if not (fa and fb) or fa.group(2) != fb.group(2):
            return False
        ta, tb = (" ".join(_GOAL_SESSION.sub(r"\1N:", f.group(1)).split()) for f in (fa, fb))
        if ta != tb:
            return False
        cut = max(len(fa.group(1)), len(fb.group(1))) >= _F099_INTENT_CHARS
        return not cut or (a_root is not None and a_root == b_root)
    a, b = (_TICK_TIME.sub(" ", _GOAL_SESSION.sub(r"\1N:", d)) for d in (a_desc, b_desc))
    return _numbers(a) == _numbers(b) and _negations(a) == _negations(b) and _terms(a) == _terms(b)


def _f099_root(context: str | None) -> str | None:
    """The root intention an F099 decision recorded in its ``context`` JSON, or None."""
    try:
        root = json.loads(context or "").get("root_id")
    except (ValueError, AttributeError):
        return None
    return str(root) if root else None


async def _group_decisions(
    brain: "Brain",
    results: list[PipelineResult],
    settings: "Settings",
    tr: Any,
    search_types: list[str],
    query: str,
    acc: "_PipelineAccumulator",
) -> list[PipelineResult]:
    """recall_deep_decision_grouping (off: ``results`` itself). Two steps on the rows the text shows.

    (1) One row per (type, id): a decision found by Stage 2 and by Stage 3 renders once, as the Brain hit at its own
    place with its own score (its line carries the outcome); without a Brain hit the first copy stays. The trace keeps
    every leg on the candidate (``also_via``). (2) Near-duplicate decisions: pairs at cosine >=
    recall_deep_decision_grouping_threshold (one pgvector query) are candidates; a pair groups only with the same
    outcome, neither side superseding or superseded, no ``contradicts`` edge between them (``brain.graph_edges``, read
    in the same query), the same numbers (tick timestamps aside), negations, actions and comparison words. Newest
    first and non-transitive: a decision joins the most similar kept group whose every member it pairs with, else it
    starts one. The group's strongest row (highest score, so after B's gating; the newest on a tie) is the one shown,
    at the group's best place, with ``metadata["similar"]`` (the count and the first and newest days) and
    ``["grouped_ids"]``; the others are dropped ``GROUPED`` under it. A query that asks for history is not grouped. A
    failed query leaves the decisions ungrouped.
    """
    if not getattr(settings, "recall_deep_decision_grouping_enabled", False):
        return results
    is_shown = [section_shown(text_section(r), search_types) for r in results]
    # A Brain search hit keeps its own place and score; another leg's copy of it goes.
    brain_hits = {r.id for r, sh in zip(results, is_shown) if sh and r.source == "brain"}
    first: set[tuple[str, UUID]] = set()
    out: list[PipelineResult] = []
    for r, sh in zip(results, is_shown):
        k = (r.type, r.id)
        if sh:
            if k in first or (r.type == "decision" and r.id in brain_hits and r.source != "brain"):
                continue
            first.add(k)
        out.append(r)

    ids = [str(i) for t, i in first if t == "decision"]
    if len(ids) < 2 or _HISTORY_QUERY.search(query):
        return out
    threshold = float(getattr(settings, "recall_deep_decision_grouping_threshold", 0.90))

    try:
        async with brain.db.session() as s:
            pairs = (await s.execute((await vector_slot(s, brain.agent_id)).statement(
                "SELECT a.id, b.id, 1 - (a.@vector <=> b.@vector), a.created_at, b.created_at, "
                "       a.description, b.description, a.context, b.context "
                "FROM brain.decisions a JOIN brain.decisions b ON b.agent_id = a.agent_id AND a.id < b.id "
                "WHERE a.agent_id = :a AND a.id = ANY(CAST(:ids AS uuid[])) AND b.id = ANY(CAST(:ids AS uuid[])) "
                "  AND (a.@vector <=> b.@vector) <= :d "
                "  AND COALESCE(a.outcome, 'pending') = COALESCE(b.outcome, 'pending') "
                "  AND a.superseded_by IS NULL AND b.superseded_by IS NULL "
                "  AND a.created_at IS NOT NULL AND b.created_at IS NOT NULL "
                "  AND NOT EXISTS (SELECT 1 FROM brain.decisions x "
                "                  WHERE x.agent_id = a.agent_id AND x.superseded_by IN (a.id, b.id)) "
                "  AND NOT EXISTS (SELECT 1 FROM brain.graph_edges g "
                "                  WHERE g.agent_id = a.agent_id AND g.relation = 'contradicts' "
                "                    AND ((g.source_id = a.id AND g.target_id = b.id) "
                "                      OR (g.source_id = b.id AND g.target_id = a.id)))"
            ), {"a": brain.agent_id, "ids": ids, "d": 1.0 - threshold})).all()
    except Exception as exc:
        logger.warning("Decision grouping query failed; decisions stay ungrouped", exc_info=True)
        note_stage_error(acc.stage_errors, acc.stage_error_msgs, "decision_grouping", exc)
        return out

    cos: dict[tuple[UUID, UUID], float] = {}
    created: dict[UUID, datetime] = {}
    for a, b, c, a_at, b_at, a_desc, b_desc, a_ctx, b_ctx in pairs:
        created[a], created[b] = a_at, b_at
        if _may_group(a_desc, b_desc, _f099_root(a_ctx), _f099_root(b_ctx)):
            cos[a, b] = cos[b, a] = float(c)
    members: dict[UUID, list[UUID]] = {}
    for d in sorted(created, key=lambda i: (created[i], str(i)), reverse=True):
        fits = (r for r in members if (d, r) in cos and all((d, m) in cos for m in members[r]))
        best = max(fits, key=lambda r: cos[d, r], default=None)
        if best is None:
            members[d] = []
        else:
            members[best].append(d)
    rep_of = {m: rep for rep, ms in members.items() if ms for m in (rep, *ms)}
    if not rep_of:
        return out

    shown = [r.type == "decision" and section_shown(text_section(r), search_types) for r in out]
    row_of = {r.id: r for r, sh in zip(out, shown) if sh}
    # Shown: the strongest row of each group (membership above stays newest first; max keeps the newest on a tie).
    top_of = {rep: max((rep, *ms), key=lambda i: row_of[i].score or 0.0) for rep, ms in members.items() if ms}
    grouped: list[PipelineResult] = []
    placed: set[UUID] = set()
    for r, sh in zip(out, shown):
        rep = rep_of.get(r.id) if sh else None
        if rep is None:
            grouped.append(r)
            continue
        if rep not in placed:  # the group's best place
            placed.add(rep)
            days = sorted(created[i].date().isoformat() for i in (rep, *members[rep]))
            top = row_of[top_of[rep]]
            top.metadata["similar"] = (len(members[rep]), days[0], days[-1])
            # contradiction warnings name the shown row for these
            top.metadata["grouped_ids"] = [str(i) for i in (rep, *members[rep]) if i != top.id]
            grouped.append(top)
        if r.id != top_of[rep]:
            tr.group(r.id, top_of[rep], "recall_deep_decision_grouping")
    return grouped


def _apply_max_items(
    results: list[PipelineResult], settings: "Settings", tr: Any, search_types: list[str]
) -> list[PipelineResult]:
    """recall_deep_max_items with recall_deep_type_min floors.

    Only rows the text shows on a call scoped to ``search_types`` count
    (``text_section`` / ``section_shown``, the formatter's own rule); the rest
    are left in place and take no slot. The legs score on different scales,
    so this does not re-sort: it keeps shown rows by their place in
    ``results``, the pipeline's final order. Each floored type first keeps its
    first n shown rows (all of them when fewer exist); the slots left of k go
    to the remaining shown rows in order. When the floors add up to more than
    k, the floors win: the total is then the rows the floors keep, above k.
    The floors are ``recall_deep_type_min`` with the screen's
    ``recall_deep_min_*`` replacing its entry when above 0. Survivors keep their relative order; every cut row is
    recorded ``SLICED_OFF``. Off (k <= 0), or nothing to cut, returns
    ``results`` itself.
    """
    k = getattr(settings, "recall_deep_max_items", 0)
    if not isinstance(k, int) or isinstance(k, bool) or k <= 0:
        return results
    shown = [i for i, r in enumerate(results) if section_shown(text_section(r), search_types)]
    if len(shown) <= k:
        return results
    env_floors = getattr(settings, "recall_deep_type_min", None)
    floors = dict(env_floors) if isinstance(env_floors, dict) else {}
    # The screen's per-type floors, read at each cut: one above 0 replaces the env list's entry for its type.
    for rtype, n in (
        ("fact", getattr(settings, "recall_deep_min_facts", 0)),
        ("chunk", getattr(settings, "recall_deep_min_chunks", 0)),
        ("decision", getattr(settings, "recall_deep_min_decisions", 0)),
        ("episode", getattr(settings, "recall_deep_min_episodes", 0)),
    ):
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            floors[rtype] = n
    keep: set[int] = set()
    for rtype, n in floors.items():
        keep.update([i for i in shown if results[i].type == rtype][:n])
    room = k - len(keep)
    for i in shown:
        if room <= 0:
            break
        if i not in keep:
            keep.add(i)
            room -= 1
    cut = set(shown) - keep
    out: list[PipelineResult] = []
    for i, r in enumerate(results):
        if i in cut:
            tr.drop(r.id, r.type, SLICED_OFF, "recall_deep_max_items")
        else:
            out.append(r)
    # A correction label whose fact was cut says so, as a one-end contradiction warning does.
    facts = {str(r.id) for r in out if r.type == "fact" and section_shown(text_section(r), search_types)}
    for i, r in enumerate(out):
        succ = r.metadata.get("correction_of")
        if succ and succ[0] not in facts:
            out[i] = replace(r, metadata={**r.metadata, "correction_label": _correction_label(*succ, shown=False)})
    return out


# Sources whose facts are corrections of a stated error (F039), not plain updates.
_CORRECTION_SOURCES = ("inline_correction", "correction_extraction")

# Successor sources that only restate what was known (sleep re-summaries): never evidence that a claim changed.
_RESTATING_SOURCES = ("reflection", "sleep_reflection")

# Conversation passages (dialogue chunks, episode summaries) that repeat the old claim of a superseded fact whose
# active successor is in the result. All of: the predecessor was not merged away; the old claim was stated IN the
# passage's conversation (its source episode, or, with none recorded, said between the conversation's start and end),
# since a superseded_by link alone also joins the next entry of a recurring log or a restatement; the successor is
# not a reflection; the two facts do not name different event days (a later entry is not an update, as F075 skips
# supersession on date disagreement); the passage's conversation ENDED before the successor was said (so the
# correction's own conversation, which quotes the mistake, never qualifies, nor does one with an unknown end); it is
# not the successor's source conversation; it is at least :min alike to the old claim AND closer to the old claim
# than to the new one (cheap evidence that it asserts the old claim).
_CORRECTED_PASSAGES_SQL = """
WITH succ AS (
    SELECT f.id, f.@vector, COALESCE(f.mentioned_at, f.learned_at) AS said_at, f.source_episode_id, f.event_date,
           (f.source = ANY(CAST(:corr_sources AS text[])) OR 'correction' = ANY(COALESCE(f.tags, '{}'))) AS is_corr
    FROM heart.facts f
    WHERE f.agent_id = :a AND f.id = ANY(CAST(:fids AS uuid[])) AND f.active AND f.@vector IS NOT NULL
        AND COALESCE(f.source, '') <> ALL(CAST(:restating AS text[]))
), pairs AS (
    SELECT s.id AS succ_id, s.@vector AS s_emb, s.said_at, s.source_episode_id, s.is_corr, p.@vector AS p_emb,
           p.source_episode_id AS p_episode, COALESCE(p.mentioned_at, p.learned_at) AS p_said_at
    FROM succ s
    JOIN heart.facts p ON p.agent_id = :a AND p.superseded_by = s.id AND NOT p.active
        AND p.deactivation_reason IS DISTINCT FROM 'merged' AND p.@vector IS NOT NULL
        AND (p.event_date IS NULL OR s.event_date IS NULL OR p.event_date = s.event_date)
), passages AS (
    SELECT c.id, c.@vector, e.id AS episode_id, e.started_at, e.ended_at
    FROM heart.episode_chunks c JOIN heart.episodes e ON e.id = c.episode_id
    WHERE c.agent_id = :a AND c.id = ANY(CAST(:cids AS uuid[])) AND c.source_kind = 'dialogue'
        AND c.@vector IS NOT NULL
    UNION ALL
    SELECT e.id, e.@vector, e.id, e.started_at, e.ended_at
    FROM heart.episodes e
    WHERE e.agent_id = :a AND e.id = ANY(CAST(:eids AS uuid[])) AND e.@vector IS NOT NULL
)
SELECT DISTINCT ON (x.id) x.id, pr.succ_id, pr.is_corr
FROM passages x
JOIN pairs pr ON x.ended_at < pr.said_at AND x.episode_id IS DISTINCT FROM pr.source_episode_id
    AND (pr.p_episode = x.episode_id
         OR (pr.p_episode IS NULL AND pr.p_said_at BETWEEN x.started_at AND x.ended_at))
WHERE 1 - (x.@vector <=> pr.p_emb) >= :min AND (x.@vector <=> pr.p_emb) < (x.@vector <=> pr.s_emb)
ORDER BY x.id, x.@vector <=> pr.p_emb
"""


def _correction_label(succ: str, is_corr: bool, shown: bool = True) -> str:
    """The words of a correction label. The text may list the fact anywhere (temporal sorting and session grouping
    reorder rows), so the label never says where; a fact the cap cut gets its full id and "not shown here"."""
    where = f"{succ[:8]}, listed in this result" if shown else f"{succ}, not shown here"
    return f"older; corrected later by fact {where}" if is_corr else f"older; a newer fact exists (fact {where})"


async def _apply_source_rules(
    heart: Heart,
    results: list[PipelineResult],
    settings: Settings,
    tr: Any,
    *,
    search_types: list[str] | None = None,
    stage_errors: dict[str, int] | None = None,
    stage_error_msgs: dict[str, str] | None = None,
) -> list[PipelineResult]:
    """Conversation passages in a deep recall, three switches, each read per call.

    ``recall_deep_chunk_per_episode_enabled``: a dialogue chunk whose cosine to an earlier kept chunk of its
    conversation is at least ``recall_deep_chunk_repeat_threshold``, or that comes after
    ``recall_deep_chunk_per_episode_max`` kept chunks of it (0 = no cap), is recorded ``DEDUPED``. Document chunks and
    chunks of an unknown conversation are left alone.
    ``recall_deep_correction_labels_enabled``: a dialogue chunk or episode summary that repeats the old
    claim of a superseded fact whose successor the text shows on ``search_types`` (``_CORRECTED_PASSAGES_SQL``) gets
    ``metadata["correction_label"]`` (and ``["correction_of"]``, for ``_apply_max_items`` to reword) and moves below
    the successor in ``results``; its score is unchanged and it is never dropped. The dedup runs first, on the
    original ranking. ``recall_deep_source_dates_enabled``: dialogue chunks and episodes get
    ``metadata["episode_date"]``, the conversation's start day (a chunk's own time can be its ingestion). All off:
    ``results`` itself, no query. A failed lookup leaves ``results`` as it is.
    """
    labels = getattr(settings, "recall_deep_correction_labels_enabled", False) is True
    dates = getattr(settings, "recall_deep_source_dates_enabled", False) is True
    per_episode = getattr(settings, "recall_deep_chunk_per_episode_enabled", False) is True
    cids = [str(r.id) for r in results if r.type == "chunk"]
    eids = [str(r.id) for r in results if r.type == "episode"]
    if not (labels or dates or per_episode) or not (cids or eids):
        return results
    from sqlalchemy import text as sa_text

    try:
        async with heart.db.session() as s:
            # id -> (episode id, conversation start); only dialogue chunks and episodes are listed.
            src = {
                str(row[0]): (str(row[1]), row[2])
                for row in await s.execute(sa_text(
                    "SELECT c.id, c.episode_id, e.started_at FROM heart.episode_chunks c "
                    "JOIN heart.episodes e ON e.id = c.episode_id "
                    "WHERE c.agent_id = :a AND c.id = ANY(CAST(:cids AS uuid[])) AND c.source_kind = 'dialogue' "
                    "UNION ALL SELECT e.id, e.id, e.started_at FROM heart.episodes e "
                    "WHERE e.agent_id = :a AND e.id = ANY(CAST(:eids AS uuid[]))"
                ), {"a": heart.agent_id, "cids": cids, "eids": eids})
            }
            corrected: dict[str, tuple[str, bool]] = {}
            types = search_types or ["all"]
            fids = [str(r.id) for r in results if r.type == "fact" and section_shown(text_section(r), types)]
            if labels and fids:
                min_sim = float(getattr(settings, "recall_deep_correction_label_min_similarity", 0.6))
                live = await vector_slot(s, heart.agent_id)
                corrected = {
                    str(row[0]): (str(row[1]), bool(row[2]))
                    for row in await s.execute(live.statement(_CORRECTED_PASSAGES_SQL), {
                        "a": heart.agent_id, "fids": fids, "cids": cids, "eids": eids, "min": min_sim,
                        "corr_sources": list(_CORRECTION_SOURCES), "restating": list(_RESTATING_SOURCES),
                    })
                }
            # Pairs of shown chunks of one conversation at cosine >= the threshold; a missing embedding is no repeat.
            repeats: set[frozenset[str]] = set()
            if per_episode and len(cids) > 1:
                repeats = {
                    frozenset((str(row[0]), str(row[1])))
                    for row in await s.execute((await vector_slot(s, heart.agent_id)).statement(
                        "SELECT a.id, b.id FROM heart.episode_chunks a JOIN heart.episode_chunks b "
                        "ON b.episode_id = a.episode_id AND b.id > a.id AND b.agent_id = a.agent_id "
                        "WHERE a.agent_id = :a AND a.id = ANY(CAST(:cids AS uuid[])) "
                        "AND b.id = ANY(CAST(:cids AS uuid[])) AND 1 - (a.@vector <=> b.@vector) >= :t"
                    ), {"a": heart.agent_id, "cids": cids,
                        "t": float(getattr(settings, "recall_deep_chunk_repeat_threshold", 0.9))})
                }
    except Exception as exc:
        logger.warning("recall_deep source lookup failed; passages render unlabelled", exc_info=True)
        note_stage_error(stage_errors, stage_error_msgs, "source_rules", exc)
        return results

    out: list[PipelineResult] = []
    for r in results:
        key, meta = str(r.id), {}
        if dates and key in src and r.type in ("chunk", "episode"):
            meta["episode_date"] = src[key][1].astimezone(UTC).date().isoformat()
        if key in corrected:
            meta["correction_of"] = corrected[key]
            meta["correction_label"] = _correction_label(*corrected[key])
        out.append(replace(r, metadata={**r.metadata, **meta}) if meta else r)

    if per_episode:
        cap = int(getattr(settings, "recall_deep_chunk_per_episode_max", 0))
        shown: dict[str, list[str]] = {}  # conversation -> ids of its chunks kept so far
        kept: list[PipelineResult] = []
        for r in out:
            ep = src.get(str(r.id), (None,))[0] if r.type == "chunk" else None
            if ep is not None:
                mine = shown.setdefault(ep, [])
                if (cap and len(mine) >= cap) or any(frozenset((c, str(r.id))) in repeats for c in mine):
                    tr.drop(r.id, r.type, DEDUPED, "chunk_per_episode")
                    continue
                mine.append(str(r.id))
            kept.append(r)
        out = kept

    if corrected:
        # A labelled passage above its successor moves to below it (in the list; the text may reorder rows).
        fact_pos = {str(r.id): i for i, r in enumerate(out) if str(r.id) in fids}
        waiting: dict[str, list[PipelineResult]] = {}
        moved: list[PipelineResult] = []
        for i, r in enumerate(out):
            succ = corrected[str(r.id)][0] if str(r.id) in corrected and r.type in ("chunk", "episode") else None
            if succ is not None and fact_pos.get(succ, -1) > i:
                waiting.setdefault(succ, []).append(r)
                continue
            moved.append(r)
            if r.type == "fact":
                moved.extend(waiting.pop(str(r.id), []))
        out = moved
    return out


def _heart_results_to_pipeline(
    heart_results: list["RecallResult"],
) -> list[PipelineResult]:
    """Convert Heart RecallResults into PipelineResults.

    Forwards the full ``RecallResult.metadata`` dict so future consumers
    don't have to amend this conversion when they add new keys. Strips
    only the ``event_date`` value when it's None (F075: avoid a False-y
    placeholder that breaks ``"event_date" in metadata`` consumer checks),
    and the 097 ``valid_from``/``valid_to``/``mentioned_at`` the same way.
    """
    out: list[PipelineResult] = []
    for r in heart_results:
        meta = dict(r.metadata) if r.metadata else {}
        # F075: omit the key entirely when None so ``in metadata``
        # presence checks correctly distinguish "no date" from "present".
        # 097: the same for event time and statement time.
        for key in ("event_date", "valid_from", "valid_to", "mentioned_at"):
            if meta.get(key) is None:
                meta.pop(key, None)
        out.append(
            PipelineResult(
                id=r.id,
                type=r.type,
                description=r.summary,
                score=r.score,
                source="heart",
                metadata=meta,
            )
        )
    return out


async def _query_gate(
    session: "AsyncSession",
    brain: "Brain",
    query: str,
    settings: "Settings",
    activated: list[tuple[UUID, str, float, int]],
    winning_seed: dict[UUID, UUID],
    seed_by_id: dict[str, tuple[UUID, str, float]],
    acc: _PipelineAccumulator,
) -> list[tuple[UUID, str, float, int]]:
    """F105 Task 5: scale each spreading row by its relevance to the query.

    Each row's activation is multiplied by ``gate_factor(cos(node, q),
    cos(winning seed, q))``, which is in [0, 1], and the rows are re-sorted by
    the gated value (stably, so ties keep the CTE's order) for the result cap.
    A node without an embedding gets ``spreading_query_gate_unembedded_factor``
    (1.0, neutral, by default); a seed without one is neutral. With no
    embedder, or an empty query vector, the rows come back unchanged, and so
    they do on any failure, counted in ``acc.stage_errors["spreading_query_gate"]``:
    the gate fails open, and a failure never turns spreading into the 1-hop
    fallback. Neither does a gate that prunes every row below the floor: Stage
    4 then returns no spreading row and skips the fallback, which exists for
    resolution failures and would re-add the pruned rows ungated.

    The CTE's over-fetch window (``_SPREADING_OVERFETCH_LIMIT``) is cut before
    this runs, so the gate cannot pull in a row that window left out.
    """
    embedder = getattr(brain, "embeddings", None)
    if not embedder:
        return activated
    try:
        from nous.brain.spreading_activation import gate_factor, query_cosines

        # The chunk and exemplar legs embed the same query: an LRU hit when
        # their embed succeeded. A failure is not cached, so fail_fast keeps an
        # outage from costing this gate the full budget again.
        query_vec = await embed_query(embedder, query, fail_fast=True)
        if not query_vec:
            return activated
        nodes: dict[UUID, str] = {nid: ntype for nid, ntype, _a, _d in activated}
        for nid, _ntype, _a, _d in activated:
            seed = seed_by_id.get(str(winning_seed.get(nid)))
            if seed is not None:
                nodes.setdefault(seed[0], seed[1])
        # A savepoint, so a SQL failure here (a statement timeout, a vector
        # dimension mismatch) rolls back only this read: Stage 4 reuses the
        # session for content resolution, which an aborted transaction fails.
        async with session.begin_nested():
            cos = await query_cosines(session, brain.agent_id, list(nodes.items()), query_vec)
        mode = str(getattr(settings, "spreading_query_gate_mode", "seed_relative"))
        q_lo = float(getattr(settings, "spreading_query_gate_q_lo", 0.0))
        q_hi = float(getattr(settings, "spreading_query_gate_q_hi", 1.0))
        s_min = float(getattr(settings, "spreading_query_gate_seed_min", 0.19))
        unembedded = float(getattr(settings, "spreading_query_gate_unembedded_factor", 1.0))
        gated: list[tuple[UUID, str, float, int]] = []
        for nid, ntype, activation, depth in activated:
            seed_id = winning_seed.get(nid)
            factor = gate_factor(
                cos.get(nid), cos.get(seed_id) if seed_id is not None else None,
                mode, q_lo, q_hi, s_min, unembedded,
            )
            gated.append((nid, ntype, activation * factor, depth))
        gated.sort(key=lambda r: r[2], reverse=True)
        logger.debug(
            "Spreading query gate (%s): %d rows, %d without a node embedding (factor %s)",
            mode, len(gated), sum(1 for nid, *_ in activated if cos.get(nid) is None), unembedded,
        )
        return gated
    except Exception as exc:
        logger.debug("Spreading query gate failed; rows stay ungated", exc_info=True)
        note_stage_error(acc.stage_errors, acc.stage_error_msgs, "spreading_query_gate", exc)
        return activated


class _PathAAssociativeGate:
    """F106 Task 1: gate Path A neighbours reached through an associative edge.

    Stage 2b builds one per recall when ``graph_associative_query_gate_enabled``
    and calls :meth:`apply` on each ``brain.neighbors`` batch, before its
    best-path comparison, so that comparison sees gated scores. Only a batch
    holding an associative neighbour (``is_associative``) costs anything: the
    query is embedded on the first such batch, at most once per recall (a
    failed embed is not retried), and each such batch reads ``query_cosines``
    in a short savepointed session of its own.

    - ``raw`` mode reads only the associative neighbours' cosines. A neighbour
      with ``cos(neighbour, q) < min_cosine`` is dropped (factor 0.0); any other
      keeps factor 1.0, so its score is unchanged.
    - ``seed_relative`` mode also reads the seed's cosine and sets the factor
      to ``gate_factor(cos_n, cos_seed, "seed_relative", 0, 1, seed_min)``; a
      neighbour whose factor is below ``drop_below`` is dropped.

    A neighbour without an embedding is neutral in both modes (factor 1.0,
    kept): absence is not a relevance value. Non-associative neighbours keep
    ``query_gate_factor=None``. No embedder or an empty query vector leaves the
    batch ungated; any failure does too, counted in
    ``acc.stage_errors["path_a_associative_gate"]``. Path A always goes on.
    """

    def __init__(
        self, brain: Brain, query: str, settings: Settings, acc: _PipelineAccumulator,
    ) -> None:
        self.brain = brain
        self.query = query
        self.acc = acc
        # getattr defaults mirror the Settings defaults, for settings objects
        # that predate these fields.
        self.mode = str(getattr(settings, "graph_associative_query_gate_mode", "raw"))
        self.min_cosine = float(getattr(settings, "graph_associative_query_gate_min_cosine", 0.31))
        self.seed_min = float(getattr(settings, "graph_associative_query_gate_seed_min", 0.19))
        self.drop_below = float(getattr(settings, "graph_associative_query_gate_drop_below", 0.0))
        self._query_vec: list[float] | None = None
        self._embedded = False

    async def apply(
        self, seed_id: UUID, seed_type: str, neighbors: list[NeighborResult],
    ) -> tuple[dict[UUID, float | None], set[UUID]]:
        """Set ``query_gate_factor`` on the batch's associative neighbours.

        Returns ``(cosines, dropped)``: ``cos(neighbour, q)`` for each neighbour
        the gate read (None without an embedding), and the ids to drop. Both are
        empty when the batch is left ungated."""
        assoc = [
            n for n in neighbors
            if n.node_type != "decision" and is_associative(n.edge_relation, n.extraction_method)
        ]
        if not assoc:
            return {}, set()
        embedder = getattr(self.brain, "embeddings", None)
        if not embedder:
            return {}, set()
        try:
            from nous.brain.spreading_activation import gate_factor, query_cosines

            if self.mode not in ("raw", "seed_relative"):
                raise ValueError(f"unknown associative query gate mode {self.mode!r}")
            if not self._embedded:
                self._embedded = True
                self._query_vec = await embed_query(embedder, self.query, fail_fast=True)
            if not self._query_vec:
                return {}, set()
            nodes = [(n.id, n.node_type) for n in assoc]
            if self.mode == "seed_relative":
                nodes.append((seed_id, seed_type))
            # A savepoint, as in _query_gate: a failed read rolls back only itself.
            async with self.brain.db.session() as session:
                async with session.begin_nested():
                    cos = await query_cosines(session, self.brain.agent_id, nodes, self._query_vec)
            factors: dict[UUID, float] = {}
            dropped: set[UUID] = set()
            for n in assoc:
                c = cos.get(n.id)
                if self.mode == "seed_relative":
                    factor = gate_factor(c, cos.get(seed_id), "seed_relative", 0.0, 1.0, self.seed_min)
                    drop = factor < self.drop_below
                else:
                    drop = c is not None and c < self.min_cosine
                    factor = 0.0 if drop else 1.0
                factors[n.id] = factor
                if drop:
                    dropped.add(n.id)
        except Exception as exc:
            logger.debug("Path A associative query gate failed; the batch stays ungated", exc_info=True)
            note_stage_error(self.acc.stage_errors, self.acc.stage_error_msgs, "path_a_associative_gate", exc)
            return {}, set()
        for n in assoc:
            n.query_gate_factor = factors[n.id]
        return {n.id: cos.get(n.id) for n in assoc}, dropped


class _LinkedDecisionGate:
    """Recall quality B: weigh Stage 2 decisions by their own closeness to the query.

    Built once per recall when ``recall_deep_linked_decision_relevance_enabled``.
    :meth:`apply` runs on each seed's ``brain.neighbors`` batch before the best-path
    comparison: it sets each decision's ``query_gate_factor`` to F105's
    ``seed_relative`` factor (so ``_score_memory_neighbor`` scales the inherited score,
    and the later adjacency boost only multiplies the scaled one) and returns the ids
    below ``recall_deep_linked_decision_min_similarity`` (0 drops none). A decision
    without an embedding keeps factor 1.0 and cosine None. The query is embedded once;
    no embedder, an empty vector or any failure leaves the batch ungated, counted in
    ``acc.stage_errors["linked_decision_gate"]``.
    """

    def __init__(self, brain: Brain, query: str, settings: Settings, acc: _PipelineAccumulator) -> None:
        self.brain = brain
        self.query = query
        self.acc = acc
        self.settings = settings
        self._query_vec: list[float] | None = None
        self._embedded = False

    async def apply(
        self, seed_id: UUID, seed_type: str, neighbors: list[NeighborResult],
    ) -> tuple[dict[UUID, float | None], set[UUID]]:
        decisions = [n for n in neighbors if n.node_type == "decision"]
        # Read at each use, so a change on the settings screen applies at once.
        seed_min = float(getattr(self.settings, "graph_associative_query_gate_seed_min", 0.19))
        min_cosine = float(getattr(self.settings, "recall_deep_linked_decision_min_similarity", 0.0))
        embedder = getattr(self.brain, "embeddings", None)
        if not decisions or not embedder:
            return {}, set()
        try:
            from nous.brain.spreading_activation import gate_factor, query_cosines

            if not self._embedded:
                self._embedded = True
                self._query_vec = await embed_query(embedder, self.query, fail_fast=True)
            if not self._query_vec:
                return {}, set()
            nodes = [(n.id, "decision") for n in decisions] + [(seed_id, seed_type)]
            async with self.brain.db.session() as session:
                async with session.begin_nested():
                    cos = await query_cosines(session, self.brain.agent_id, nodes, self._query_vec)
            factors = {
                n.id: gate_factor(cos.get(n.id), cos.get(seed_id), "seed_relative", 0.0, 1.0, seed_min)
                for n in decisions
            }
        except Exception as exc:
            logger.debug("Linked-decision gate failed; the batch stays ungated", exc_info=True)
            note_stage_error(self.acc.stage_errors, self.acc.stage_error_msgs, "linked_decision_gate", exc)
            return {}, set()
        dropped: set[UUID] = set()
        for n in decisions:
            n.query_gate_factor = factors[n.id]
            c = cos.get(n.id)
            if min_cosine > 0 and c is not None and c < min_cosine:  # 0 is off, even for a negative cosine
                dropped.add(n.id)
        return {n.id: cos.get(n.id) for n in decisions}, dropped


async def _apply_graph_adjacency_boost(
    brain: "Brain",
    results: list[PipelineResult],
    *,
    alpha: float = 0.15,
    stage_errors: dict[str, int] | None = None,
    stage_error_msgs: dict[str, str] | None = None,
) -> list[PipelineResult]:
    """Boost candidates connected to other candidates via graph edges.

    Hypothesis (gbrain-inspired): when several retrieved items belong to
    the same semantic cluster (connected by sleep-built inferred edges,
    F040 graph densification), they reinforce each other — the cluster
    is more likely to be the right answer.

    Algorithm:
        1. Find edges in ``brain.graph_edges`` where BOTH endpoints are in
           the candidate set.
        2. Sum edge weights per candidate to get an "adjacency degree".
        3. Apply multiplicative boost: ``score *= (1 + alpha * d/max_d)``.
        4. Re-sort by boosted score.

    Fails open: any DB error returns the original list unchanged, counted in
    ``stage_errors["adjacency_boost"]`` when the caller passes the maps.
    """
    from sqlalchemy import text as sa_text

    if not results or len(results) < 2:
        return results

    candidate_ids = [str(r.id) for r in results]
    # N3: optionally exclude deterministic/structural edges, matching the
    # clause `_record_recall_reactivation` already carries below. Measured
    # on a 60-query prod clone: recall@10 +0.0900 (p=2.7e-5), MRR +0.0239,
    # nDCG@10 +0.0709, all four strata directionally positive. The MECHANISM
    # is unestablished — the "structural stars dominate the degree sum"
    # account was tested and failed (degree concentration 0.511 vs 0.497).
    # This comment states the measurement, not a cause.
    deterministic_clause = (
        "  AND extraction_method IS DISTINCT FROM 'deterministic' "
        if getattr(
            getattr(brain, "settings", None),
            "graph_adjacency_boost_exclude_deterministic",
            False,
        )
        else ""
    )
    settings = getattr(brain, "settings", None)
    max_pair = getattr(settings, "graph_adjacency_max_per_pair_enabled", False) is True
    veto = getattr(settings, "graph_contradiction_veto_enabled", False) is True
    try:
        async with brain.db.session() as s:
            if max_pair or veto:
                rows = _eligible_pair_rows(
                    await _edges_among(s, brain.agent_id, results),
                    exclude_deterministic=bool(deterministic_clause), veto=veto,
                )
            else:
                # Codex round-5 P2: exclude `contradicts` so mutually
                # inconsistent candidates don't reinforce each other.
                rows = (await s.execute(sa_text(
                    "SELECT source_id::text, target_id::text, weight, consolidation_state "
                    "FROM brain.graph_edges "
                    "WHERE agent_id = :a "
                    "  AND relation != 'contradicts' "
                    f"{deterministic_clause}"
                    "  AND source_id = ANY(CAST(:ids AS uuid[])) "
                    "  AND target_id = ANY(CAST(:ids AS uuid[]))"
                ), {"a": brain.agent_id, "ids": candidate_ids})).all()
    except Exception as exc:
        # R-11: fail-open (boost is a refinement) but log — previously silent,
        # so a broken graph table degraded ranking with no operator signal.
        logger.warning("Adjacency boost failed; returning unboosted results", exc_info=True)
        note_stage_error(stage_errors, stage_error_msgs, "adjacency_boost", exc)
        return results

    # F044 v1.1: weight consolidated edges higher so STC consolidation actually
    # influences ranking — a candidate connected via a frequently-reactivated
    # (consolidated) edge gets a larger adjacency degree than one connected via a
    # provisional (tagged) edge. Inert unless tinyhippo_lite_enabled.
    # Gate on a dedicated opt-in flag, NOT the master flag: flipping
    # tinyhippo_lite_enabled alone (shadow/telemetry mode) must not change
    # ranking even when graph_adjacency_boost_enabled is on, or it contaminates
    # the A/B baseline. The boost is an active mechanism, sibling to downscale.
    s_cfg = getattr(brain, "settings", None)
    stc_on = bool(getattr(s_cfg, "tinyhippo_lite_enabled", False)) and bool(
        getattr(s_cfg, "tinyhippo_consolidated_boost_enabled", False)
    )
    cons_factor = float(getattr(s_cfg, "tinyhippo_consolidated_boost_factor", 1.0)) if stc_on else 1.0

    # degree = consolidation-scaled adjacency; raw_degree = unscaled baseline.
    # We normalize by the RAW max, not the scaled max — otherwise the ×factor
    # scales both numerator and denominator and cancels out (capping a
    # consolidated candidate's boost at the tagged ceiling instead of pushing it
    # above). With raw-max normalization a consolidated-connected candidate's
    # ratio exceeds 1.0 and the factor actually bites. When stc is off,
    # degree == raw_degree, so OFF behavior is byte-identical to pre-F044.
    # (src, tgt, effective, raw); with max_pair or veto an end is its typed (id, type), so a reused UUID of another
    # type does not share a candidate's degree
    typed = max_pair or veto
    contribs: list[tuple[Any, Any, float, float]] = []
    for row in rows:
        w = float(row[2] or 0.0)
        eff = w * cons_factor if (stc_on and len(row) > 3 and row[3] == "consolidated") else w
        ends = ((row[0], row[4]), (row[1], row[5])) if typed else (row[0], row[1])
        contribs.append((*ends, eff, w))
    if max_pair:
        # graph_adjacency_max_per_pair_enabled: parallel and reverse rows of one unordered typed pair count once,
        # with the pair's largest effective weight in the numerator and its largest raw weight in the normaliser.
        best: dict[frozenset, tuple[Any, Any, float, float]] = {}
        for row, (src, tgt, eff, w) in zip(rows, contribs, strict=True):
            key = _pair_key(row)
            prev = best.get(key)
            best[key] = (src, tgt, max(eff, prev[2]), max(w, prev[3])) if prev else (src, tgt, eff, w)
        contribs = list(best.values())

    degree: dict[Any, float] = {}
    raw_degree: dict[Any, float] = {}
    for src, tgt, eff, w in contribs:
        degree[src] = degree.get(src, 0.0) + eff
        degree[tgt] = degree.get(tgt, 0.0) + eff
        raw_degree[src] = raw_degree.get(src, 0.0) + w
        raw_degree[tgt] = raw_degree.get(tgt, 0.0) + w

    if not degree:
        return results
    max_deg = max(raw_degree.values())
    if max_deg <= 0:
        return results

    boosted = []
    for r in results:
        d = degree.get((str(r.id), r.type) if typed else str(r.id), 0.0)
        boost = 1.0 + alpha * (d / max_deg)
        boosted.append(replace(r, score=(r.score or 0.0) * boost))
    boosted.sort(key=lambda r: r.score or 0.0, reverse=True)
    return boosted


def _contradiction_select(agent_id: str, nodes: set[tuple[UUID, str]], *, veto: bool) -> Any:
    """Stage 5's query: this agent's ``contradicts`` edges with both ends among the ids of the typed ``nodes``. With
    ``veto`` (graph_contradiction_veto_enabled), which can leave out the partner its positive link used to bring in,
    either end among ``nodes``, by type and id, is enough, and a fact end must be active: a retired partner is never
    shown as a live conflict."""
    from sqlalchemy import or_, tuple_

    from nous.storage.models import Fact
    from nous.storage.models import GraphEdge as GE

    ids = {i for i, _t in nodes}
    ends = [GE.source_id.in_(ids), GE.target_id.in_(ids)]
    if veto:
        live_fact = select(Fact.id).where(Fact.agent_id == agent_id, Fact.active == True)  # noqa: E712
        ends = [
            or_(tuple_(GE.source_id, GE.source_type).in_(nodes), tuple_(GE.target_id, GE.target_type).in_(nodes)),
            or_(GE.source_type != "fact", GE.source_id.in_(live_fact)),
            or_(GE.target_type != "fact", GE.target_id.in_(live_fact)),
        ]
    return select(GE).where(GE.agent_id == agent_id, GE.relation == "contradicts", *ends)


async def _edges_among(session: Any, agent_id: str, results: list[PipelineResult]) -> list[Any]:
    """Every ``graph_edges`` row of ``agent_id`` with both typed ends among ``results``, any relation or method
    (graph fixes 2026-12-13: conflicts are read before negative or deterministic rows are left out). Columns:
    source_id, target_id (text), weight, consolidation_state, source_type, target_type, relation, extraction_method."""
    from sqlalchemy import text as sa_text

    nodes = {(str(r.id), r.type) for r in results}
    rows = (await session.execute(sa_text(
        "SELECT source_id::text, target_id::text, weight, consolidation_state, "
        "       source_type, target_type, relation, extraction_method "
        "FROM brain.graph_edges "
        "WHERE agent_id = :a "
        "  AND source_id = ANY(CAST(:ids AS uuid[])) "
        "  AND target_id = ANY(CAST(:ids AS uuid[]))"
    ), {"a": agent_id, "ids": [str(r.id) for r in results]})).all()
    # a node of another type that reuses a candidate's UUID is not a candidate
    return [r for r in rows if (r[0], r[4]) in nodes and (r[1], r[5]) in nodes]


def _pair_key(row: Any) -> frozenset:
    """The unordered typed pair of an :func:`_edges_among` row."""
    return frozenset({(row[0], row[4]), (row[1], row[5])})


def _eligible_pair_rows(rows: list[Any], *, exclude_deterministic: bool, veto: bool) -> list[Any]:
    """The positive rows the adjacency boost and the recall touch may use: never ``contradicts``, no deterministic
    row when ``exclude_deterministic``, and with ``veto`` no row of a pair that also has a ``contradicts`` row."""
    conflicts = {_pair_key(r) for r in rows if r[6] == "contradicts"} if veto else set()
    return [
        r for r in rows
        if r[6] != "contradicts"
        and not (exclude_deterministic and r[7] == "deterministic")
        and _pair_key(r) not in conflicts
    ]


def _apply_spreading_rescore(
    results: list[PipelineResult], rescore: dict[UUID, float], beta: float, tr: Any
) -> list[PipelineResult]:
    """F105 Task 8: raise each recall candidate's score by its spreading activation.

    A non-spreading result with an activation ``a`` in ``rescore`` scores
    ``min(1.0, score * (1 + beta * a))``, recorded as a ``spreading_rescore``
    mutation. Only a raise is applied: a score already above 1 (the adjacency
    boost can put one there) or a missing one is left alone, so a direct hit is
    never demoted. Spreading rows are skipped; seeds have no entry (Stage 4
    leaves them out of ``rescore``). Positions are kept: the ``rerank_by_score``
    sort, when on, is what turns a raise into a rank gain.
    """
    out: list[PipelineResult] = []
    for r in results:
        a = rescore.get(r.id)
        if a is not None and r.source != "spreading_activation" and r.score is not None:
            after = min(1.0, r.score * (1.0 + beta * a))
            if after > r.score:
                tr.mutate(r.id, r.type, "spreading_rescore", r.score, after)
                r = replace(r, score=after)
        out.append(r)
    return out


async def _record_recall_reactivation(
    brain: "Brain", results: list[PipelineResult],
    *,
    stage_errors: dict[str, int] | None = None,
    stage_error_msgs: dict[str, str] | None = None,
) -> None:
    """F044 v1.1: buffer edges among co-retrieved results as STC reactivations.

    An edge whose BOTH endpoints appear in this recall's final result set was
    reactivated by the retrieval (retrieval == reactivation). We read those
    edges (excluding ``contradicts``, mirroring the adjacency boost) and buffer
    their (source, target, relation) keys in-process; the ltp write happens at
    the next sleep flush. Fails open — reinforcement is best-effort.

    Deterministic/structural edges (``extraction_method = 'deterministic'`` —
    F070 chunk ``part_of`` anchors etc.) are excluded: the write-side LTP hook
    and the downscale both skip them, so reinforcing them here would inflate
    consolidation telemetry and hand structural anchors the consolidated boost.
    This keeps all three F044 reinforcement touchpoints on the same eligible set.
    """
    from sqlalchemy import text as sa_text

    if not results or len(results) < 2:
        return
    candidate_ids = [str(r.id) for r in results]
    settings = getattr(brain, "settings", None)
    veto = getattr(settings, "graph_contradiction_veto_enabled", False) is True
    try:
        async with brain.db.session() as s:
            if veto:
                # graph_contradiction_veto_enabled: a conflicting pair's positive rows are not reinforced either.
                rows = [
                    (r[0], r[1], r[6]) for r in _eligible_pair_rows(
                        await _edges_among(s, brain.agent_id, results), exclude_deterministic=True, veto=True,
                    )
                ]
            else:
                rows = (await s.execute(sa_text(
                    "SELECT source_id::text, target_id::text, relation "
                    "FROM brain.graph_edges "
                    "WHERE agent_id = :a "
                    "  AND relation != 'contradicts' "
                    "  AND extraction_method IS DISTINCT FROM 'deterministic' "
                    "  AND source_id = ANY(CAST(:ids AS uuid[])) "
                    "  AND target_id = ANY(CAST(:ids AS uuid[]))"
                ), {"a": brain.agent_id, "ids": candidate_ids})).all()
    except Exception as exc:
        logger.warning("F044 recall reactivation read failed; skipping", exc_info=True)
        note_stage_error(stage_errors, stage_error_msgs, "recall_reactivation", exc)
        return
    if rows:
        from nous.brain.tinyhippo_lite import record_recall_touches
        record_recall_touches(
            [(src, tgt, rel) for src, tgt, rel in rows], brain.agent_id
        )


async def _attach_fact_source_episodes(
    heart: "Heart", results: list[PipelineResult],
    *,
    stage_errors: dict[str, int] | None = None,
    stage_error_msgs: dict[str, str] | None = None,
) -> list[PipelineResult]:
    """P1.1: batch-attach source_episode_id to fact-type PipelineResults.

    Used by the formatter to session-group the Heart Memory section. One
    SQL query for all fact IDs; failures (DB error, missing fact) leave
    metadata unchanged so the formatter falls back to flat listing.

    Chunks already carry source_episode_id from _search_episode_chunks.
    Episodes use their own id as the session. Procedures/decisions don't
    belong to a session — left untouched.
    """
    from sqlalchemy import text as sa_text
    fact_ids = [str(r.id) for r in results if r.type == "fact"]
    if not fact_ids:
        return results
    src_map: dict[str, str | None] = {}
    try:
        async with heart.db.session() as s:
            res = await s.execute(sa_text(
                "SELECT id::text, source_episode_id::text FROM heart.facts "
                "WHERE id = ANY(CAST(:ids AS uuid[])) AND agent_id = :a"
            ), {"ids": fact_ids, "a": heart.agent_id})
            rows = res.all()
        for fid, src in rows:
            src_map[fid] = src
    except Exception as exc:
        # Fail-open: formatter will fall back to flat listing.
        # Also catches test fixtures where heart.db.session() returns mocks
        # that don't fully implement the async context-manager protocol.
        logger.warning("Fact source-episode lookup failed; flat Heart listing", exc_info=True)
        note_stage_error(stage_errors, stage_error_msgs, "fact_source_episodes", exc)
        return results

    out = []
    for r in results:
        if r.type == "fact":
            src = src_map.get(str(r.id))
            if src and not r.metadata.get("source_episode_id"):
                new_md = dict(r.metadata)
                new_md["source_episode_id"] = src
                out.append(replace(r, metadata=new_md))
            else:
                out.append(r)
        else:
            out.append(r)
    return out


# K-6: merged facts per call that get their sources, and the chars per source.
_MERGE_HISTORY_HITS = 3
_MERGE_HISTORY_MAX_CHARS = 300


async def _attach_merge_history(
    heart: Heart,
    results: list[PipelineResult],
    per_fact: int,
    *,
    stage_errors: dict[str, int] | None = None,
    stage_error_msgs: dict[str, str] | None = None,
) -> list[PipelineResult]:
    """K-6: set ``metadata["merge_history"]`` on the first three facts, in
    result order, that a sleep merge built from other facts.

    One lookup for every fact in ``results`` (exemplar rows render in their own
    section, so they are left out). Scores and order do not change. A failed
    lookup leaves ``results`` as they are, which is the flag-off output.
    """
    fact_ids = [r.id for r in results if r.type == "fact" and r.metadata.get("retrieval_leg") != "exemplar"]
    if not fact_ids:
        return results
    try:
        history = await heart.facts.get_merge_history(fact_ids, per_fact=per_fact, max_chars=_MERGE_HISTORY_MAX_CHARS)
    except Exception as exc:
        logger.warning("Merge-history lookup failed; merged facts render without their sources", exc_info=True)
        note_stage_error(stage_errors, stage_error_msgs, "merge_history", exc)
        return results
    out: list[PipelineResult] = []
    left = _MERGE_HISTORY_HITS
    for r in results:
        hist = history.get(r.id) if left and r.type == "fact" else None
        if hist:
            out.append(replace(r, metadata={**r.metadata, "merge_history": hist}))
            left -= 1
        else:
            out.append(r)
    return out


async def _attach_fact_sources(
    heart: Heart,
    results: list[PipelineResult],
    *,
    stage_errors: dict[str, int] | None = None,
    stage_error_msgs: dict[str, str] | None = None,
    only_always_marked: bool = False,
) -> list[PipelineResult]:
    """K-13: set ``metadata["source"]`` on fact rows that arrived without it.

    The heart and keyed legs carry the source. Graph-reached facts (Path A
    neighbours, graph expansion, spreading) do not, so they are looked up in
    one query. No such row means no query. Exemplar rows render in their own
    section and are skipped. A failed lookup leaves the rows unmarked, which is
    the flag-off output.
    """
    missing = [
        r.id
        for r in results
        if r.type == "fact" and "source" not in r.metadata and r.metadata.get("retrieval_leg") != "exemplar"
    ]
    if not missing:
        return results
    try:
        if only_always_marked and not await heart.facts.has_outside_reports():
            return results
        sources = await heart.facts.get_sources(missing)
    except Exception as exc:
        logger.warning("Fact source lookup failed; graph-reached facts render unmarked", exc_info=True)
        note_stage_error(stage_errors, stage_error_msgs, "fact_sources", exc)
        return results
    if only_always_marked:
        sources = {i: source for i, source in sources.items() if always_marked(source)}
    return [
        replace(r, metadata={**r.metadata, "source": sources[r.id]})
        if r.type == "fact" and r.id in sources and "source" not in r.metadata
        else r
        for r in results
    ]


def _chunks_to_pipeline(
    chunk_results: list,
) -> list[PipelineResult]:
    """F067: convert chunk-search rows into PipelineResult.

    Chunks are tagged ``type="chunk"`` and ``source="heart"`` so they appear
    in the legacy Heart Memory section of the formatter without extra logic.

    P1.1: accepts both 3-tuples ``(id, content, score)`` (legacy) and
    4-tuples ``(id, content, score, episode_id)`` (new from
    _search_episode_chunks). When episode_id is present, stash it in
    metadata so the formatter can session-group.
    """
    out = []
    for row in chunk_results:
        if len(row) >= 4:
            cid, content, score, episode_id = row[0], row[1], row[2], row[3]
            md = {"source_episode_id": episode_id} if episode_id else {}
        else:
            cid, content, score = row[0], row[1], row[2]
            md = {}
        out.append(PipelineResult(
            id=cid, type="chunk", description=content, score=score,
            source="heart", metadata=md,
        ))
    return out


def _add_temporal_metadata(metadata: dict, row: Any) -> None:
    """The 097 event-time interval and statement time of a keyed row, as ISO strings, each key omitted when NULL
    (the convention ``_heart_results_to_pipeline`` keeps)."""
    for key in ("valid_from", "valid_to", "mentioned_at"):
        value = getattr(row, key, None)
        if value is not None:
            metadata[key] = value.isoformat()


def _keyed_to_pipeline(
    rows, settings: "Settings", existing_ids: set,
) -> tuple[list[PipelineResult], int]:
    """R3.3 (F085): convert keyed fact-leg rows into PipelineResults.

    Additive-only: fresh PipelineResults, id-deduped against every other
    leg, scores in a bounded band UNDER the RRF head (base - 0.005*rank,
    clamped >= 0) so keyed hits can enter context without displacing
    higher-scoring direct/chunk hits (the -5.0pp lesson).

    codex P2: metadata also carries ``subject``/``event_date`` in the exact
    convention ``_heart_results_to_pipeline`` uses (heart.py:1205-1219) —
    ``subject`` forwarded raw (``str | None``), ``event_date`` as an
    isoformat string with the key omitted entirely when absent — so
    ``_resolve_recency_conflicts`` groups keyed-only dated facts the same as
    facts surfaced via Stage 1.

    codex P2 round 6: metadata also carries ``source_episode_id`` (string,
    key omitted when absent) so the formatter's session-grouping can bucket
    keyed hits under their real episode instead of "-- Other --".
    ``_attach_fact_source_episodes`` runs BEFORE this leg's results are
    merged into ``run_recall_pipeline``'s output list (stage-order fact, not
    a bug to reorder around), so it can never attach this field to a keyed
    hit — the data has to arrive already-populated from
    ``fetch_by_entity_keys``'s own SELECT.
    """
    out: list[PipelineResult] = []
    dups = 0
    base = getattr(settings, "keyed_fact_leg_score", 0.55)
    for rank, row in enumerate(rows):
        if row.id in existing_ids:
            dups += 1
            continue
        metadata = {
            "retrieval_leg": "keyed",
            "matched_keys": int(row.matched),
            "subject": row.subject,
            "source": row.source,  # K-13
        }
        if row.event_date is not None:
            metadata["event_date"] = row.event_date.isoformat()
        # When the fact was stated; the recency resolver orders by it.
        if row.learned_at is not None:
            metadata["learned_at"] = row.learned_at.isoformat()
        _add_temporal_metadata(metadata, row)
        if row.source_episode_id:
            metadata["source_episode_id"] = row.source_episode_id
        out.append(PipelineResult(
            id=row.id, type="fact",
            description=row.content, score=max(0.0, base - 0.005 * rank),
            source="heart",
            metadata=metadata,
        ))
    return out, dups


def _exemplar_to_pipeline(
    hits: "list[ExemplarHit]", settings: "Settings", existing_ids: set,
) -> tuple[list[PipelineResult], int]:
    """F086: convert exemplar-leg hits into PipelineResults.

    Mirrors ``_keyed_to_pipeline``: additive-only, id-deduped against every
    other leg, scores in a bounded band (base - 0.005*rank, clamped >= 0) so
    exemplar hits can enter context without displacing higher-scoring
    direct/chunk hits (the -5.0pp lesson).
    """
    out: list[PipelineResult] = []
    dups = 0
    base = getattr(settings, "exemplar_leg_score", 0.55)
    for rank, hit in enumerate(hits):
        if hit.id in existing_ids:
            dups += 1
            continue
        out.append(PipelineResult(
            id=hit.id, type="fact",
            description=hit.content, score=max(0.0, base - 0.005 * rank),
            source="heart",
            metadata={
                "retrieval_leg": "exemplar",
                "label": parse_label(hit.content),
                "similarity": hit.similarity,
            },
        ))
    return out, dups


def _fold_tokens(s: "str | None") -> set:
    """R3v2: normalize + tokenize a field for word-overlap ranking. Shared by
    both the query and candidate fields so both sides fold identically."""
    return set((normalize_key(s or "", max_len=1000) or "").split())


def _rank_r2_candidates(rows: list, query: str) -> list:
    """R3v2: THE SIMULATED ROUND-2 RANKING POLICY.

    Sim-parity contract (plan Global Constraints, amendment 2): any change
    to this sort key requires MAB re-simulation before the gate-3 replay —
    this is not an implementation detail free to tune.

    Sort key: attribute-key word overlap with the query (desc) -> content
    word overlap (desc) -> recency (desc) -> id (asc, final tie-break for
    full determinism — the one documented liberty beyond the spec's three
    stated criteria).

    codex r3: returns the FULL sorted list — no K2 slice here. K2 selection
    moved to assembly time (run_recall_pipeline), where the complete
    existing_ids set across every leg is known; ranking (this function) and
    selection (how many survive, and which) are now separate concerns.
    """
    qt = _fold_tokens(query)

    def _sort_key(row):
        attr = len(qt & _fold_tokens(row.attribute_key))
        content = len(qt & _fold_tokens(row.content))
        return (-attr, -content, -row.learned_at.timestamp(), str(row.id))

    return sorted(rows, key=_sort_key)


def _keyed_r2_to_pipeline(
    rows: list, settings: "Settings", existing_ids: set,
) -> tuple[list[PipelineResult], int]:
    """R3v2: convert round-2 keyed candidates into PipelineResults.

    Clone of ``_keyed_to_pipeline`` (same matched/subject/event_date/
    source_episode_id metadata conventions) with ``retrieval_leg="keyed_r2"``
    and a band derived TWO decay steps under round-1's worst rank
    (``keyed_fact_leg_k + 1``, not ``k - 1``) — a deliberate safety margin
    (devil-P3-3) so round-2 can never outscore round-1 at any configured K;
    a fixed offset would break if K were raised. Clamped >= 0; an operator
    setting ``keyed_fact_leg_score`` near 0 has effectively disabled the leg
    already, so the degenerate clamp is an accepted edge.

    codex r3: ``rows`` is expected to already be the K2 survivors selected
    by the caller (assembly time, after filtering the full ranked candidate
    list against the complete cross-leg ``existing_ids``) — the ``dups``
    counter here is a redundant belt, not the primary dedup mechanism.
    """
    out: list[PipelineResult] = []
    dups = 0
    k = getattr(settings, "keyed_fact_leg_k", 8)
    base = max(0.0, getattr(settings, "keyed_fact_leg_score", 0.55) - 0.005 * (k + 1))
    for rank, row in enumerate(rows):
        if row.id in existing_ids:
            dups += 1
            continue
        metadata = {
            "retrieval_leg": "keyed_r2",
            "matched_keys": int(row.matched),
            "subject": row.subject,
            "source": row.source,  # K-13
        }
        if row.event_date is not None:
            metadata["event_date"] = row.event_date.isoformat()
        # When the fact was stated; the recency resolver orders by it.
        if row.learned_at is not None:
            metadata["learned_at"] = row.learned_at.isoformat()
        _add_temporal_metadata(metadata, row)
        if row.source_episode_id:
            metadata["source_episode_id"] = row.source_episode_id
        out.append(PipelineResult(
            id=row.id, type="fact",
            description=row.content, score=max(0.0, base - 0.005 * rank),
            source="heart",
            metadata=metadata,
        ))
    return out, dups


async def _search_episode_chunks(
    heart: "Heart",
    query: str,
    agent_id: str,
    limit: int,
    settings: "Settings | None" = None,
    attempted: "set[str] | None" = None,
    dropped_out: list | None = None,
    stage_errors: dict[str, int] | None = None,
    stage_error_msgs: dict[str, str] | None = None,
) -> list[tuple[UUID, str, float]]:
    """F067: search over heart.episode_chunks.

    ``attempted`` is an optional sink the helper adds ``"chunk"`` to at each
    point it is about to ISSUE a query. The caller cannot compute this: the
    vector path returns early with no embedder or an empty query vector,
    while the hybrid path still runs keyword-only in that case, so only this
    function knows whether a retrieval actually happened. Marking at the
    call site would report the leg as attempted-and-silent on a run where it
    never queried at all.

    Default (``chunk_hybrid_search_enabled`` off): vector-only cosine search,
    byte-identical to the original F067 leg; returns ``[]`` when no embedder
    is wired or the query embeds to an empty vector.

    R2 (flag on): RRF-fused vector + FTS legs via the shared
    ``heart.search.hybrid_search`` helper (the FTS leg consumes the
    ``search_tsv`` GIN index migration 050 provisioned for exactly this).
    Scores are then on the 1/k-normalized RRF [0,1] scale the coherent heart
    legs emit — not raw cosine (F080 deviant-leg renorm). With no embedder,
    the hybrid path degrades to keyword-only instead of ``[]``.

    Returns ``[(id, content, score, episode_id)]`` ordered by descending
    score. All failure modes other than the missing-embedder cases — embed
    timeout, DB error, pgvector cast failure — RAISE so the caller's
    try/except surfaces them via ``acc.stage_errors`` AND a WARN log. Silent
    fall-through to ``[]`` on embedder failure would masquerade as "no
    matches" and hide real outages.

    ``dropped_out`` (C1/F091) is forwarded to ``hybrid_search`` on the hybrid
    branch only, and is left untouched on the vector-only branch: that path's
    cut is ``ORDER BY ... LIMIT :k`` pushed into Postgres, so exactly ``limit``
    rows come back and there is no in-memory surplus to report. An empty list
    there is CORRECT but would read as "nothing was dropped", so the CALLER
    declares it with a leg ``skip_reason`` — it knows the flag, and keeping
    that knowledge there leaves this helper a pure forwarder.

    NOTE the sink is populated by ``hybrid_search`` BEFORE the content fetch
    below. If that fetch raises, the caller holds a full discard set for a
    retrieval that returned nothing, and must clear it rather than report a
    DB failure as a merge cut.
    """
    from sqlalchemy import text as sa_text
    embedder = getattr(heart, "_embeddings", None)

    if getattr(settings, "chunk_hybrid_search_enabled", False):
        from nous.heart import search as heart_search

        query_vec = None
        if embedder:
            try:
                query_vec = await embed_query(embedder, query, fail_fast=True)
            except Exception as exc:
                # A failed embed takes the keyword-only path below, as an empty one does.
                logger.warning("Embedding generation failed for chunk search, searching keywords only")
                note_stage_error(stage_errors, stage_error_msgs, "chunk_embed_fallback", exc)
        query_vec = query_vec or None  # empty or failed embed → keyword-only fallback
        # Hybrid always queries (keyword-only when the vector is absent).
        if attempted is not None:
            attempted.add("chunk")
        async with heart.db.session() as s:
            ranked = await heart_search.hybrid_search(
                s,
                "heart.episode_chunks",
                query_vec,
                query,
                agent_id,
                limit=limit,
                active_filter=False,  # chunks have no active column
                # Hold the RRF missing-leg penalty base steady while the row
                # allotment varies. Without this, episode_chunk_recall_limit
                # is a scoring knob as well as a row count, and raising it
                # DEMOTES chunks (PR #579: 20 -> 30 cost -0.83 chunks in
                # top-10 per query, with 0/60 of the added chunks reaching
                # top-10). None = previous coupled behaviour.
                penalty_limit=getattr(settings, "chunk_rrf_penalty_limit", None),
                dropped_out=dropped_out,
                any_word_fallback=True,
            )
            if not ranked:
                return []
            ids = [cid for cid, _ in ranked]
            rows = (await s.execute(sa_text(
                "SELECT id, content, episode_id FROM heart.episode_chunks "
                "WHERE id = ANY(:ids)"
            ), {"ids": ids})).all()
        by_id = {r[0]: (r[1], r[2]) for r in rows}
        return [
            (cid, by_id[cid][0], float(score), by_id[cid][1])
            for cid, score in ranked
            if cid in by_id
        ]

    if not embedder:
        return []
    query_vec = await embed_query(embedder, query, fail_fast=True)
    if not query_vec:
        return []
    # Vector path: both early returns above skip the query entirely, so
    # the leg is only attempted from here.
    if attempted is not None:
        attempted.add("chunk")
    vec_lit = "[" + ",".join(f"{v:.6f}" for v in query_vec) + "]"
    async with heart.db.session() as s:
        await set_local_ef_search(s, VECTOR_LEG_EF_SEARCH, max_scan_tuples=VECTOR_LEG_MAX_SCAN_TUPLES)
        # P1.1: include episode_id so the formatter can session-group chunks.
        rows = (await s.execute((await vector_slot(s, agent_id, query_vec)).statement(
            "SELECT id, content, 1 - (@vector <=> CAST(:v AS vector)) AS sim, episode_id "
            "FROM heart.episode_chunks "
            "WHERE agent_id = :a AND @vector IS NOT NULL "
            "ORDER BY @vector <=> CAST(:v AS vector) "
            "LIMIT :k"
        ), {"v": vec_lit, "a": agent_id, "k": limit})).all()
    return [(r[0], r[1], float(r[2]), r[3]) for r in rows]


def _f065_provenance_penalty(
    neighbor: "NeighborResult", base_score: float, decay: float, settings: "Settings"
) -> float:
    """F065: apply the inferred-edge penalty on top of F022's graph decay.

    Returns ``base_score * decay * penalty`` where ``penalty`` is
    ``settings.graph_inferred_edge_penalty`` (default 1.0 — dark launch)
    iff the neighbor's edge is `inferred`. All other tiers, plus
    spreading-activation results, pass through unchanged.

    NULL handling: ``NeighborResult.extraction_method`` defaults to
    ``'heuristic'`` at the schema, so this helper should never see None.
    The ``or "heuristic"`` is belt-and-braces (matches F065 spec NULL-handling
    rule: NULL → heuristic, fail-open).

    Spreading-activation defense in depth: SA already filters
    `relation != 'contradicts'` at spreading_activation.py:103. If a future
    inferred-tier relation bypasses the SA filter, this short-circuit keeps
    the penalty from double-applying.
    """
    if neighbor.edge_relation == "spreading_activation":
        # C-S: correct an off-by-one in the decay exponent.
        #
        # The CTE multiplies by `spreading_activation_decay` on EVERY hop
        # including the first, so `activation = seed * PROD(w) * decay^depth`.
        # Its sibling — the 1-hop leg this branch REPLACES whenever spreading
        # succeeds (Stage 4 is either/or) — scores the identical (seed, edge,
        # neighbour) triple as `seed * w`, undecayed. Multiplying again by
        # `graph_recall_decay` here made the gap 1/(0.5*0.7) = 2.857x.
        #
        # Dividing by one decay factor yields `seed * PROD(w) * decay^(depth-1)`:
        # the first hop is undecayed (it is the same edge the 1-hop leg walks,
        # so distance-1 is the baseline, not something to penalise) and each
        # ADDITIONAL hop is still discounted. Depth-1 reaches exact parity with
        # 1-hop; depth-2 keeps exactly one decay.
        #
        # The bound: under MAX aggregation the result is
        # `seed * PROD(w) * decay^(depth-1)` with every w clamped to 1.0 in the
        # CTE, so score <= seed <= 1 at any depth >= 1. F105 Task 7's `sat` and
        # `noisy_or` (`spreading_aggregation`) combine several seeds on one
        # node, so an activation can reach 1.0 and the ratio 1 / decay (2.0 at
        # the default), above every direct hit: Plan 1.2's inflation. Hence the
        # cap at 1.0, a no-op under MAX, so depth-1 parity stays exact.
        #
        # Measured counterfactual over 64 prod retrievals / 848 rendered
        # spreading rows: today and the earlier "just drop graph_recall_decay"
        # proposal (x1.43) BOTH put 0 spreading rows in the top 10 — 1.43x lifts
        # the peak to 0.479, still under the 0.72-0.83 direct-hit cutline, so it
        # is a measured no-op. Parity puts 2 there (peak 0.958) at 0.03 evictions
        # per call. Small — depth-1 is 92% inferred edges averaging weight 0.41 —
        # but non-zero, and it is a PREREQUISITE: while spreading rows cannot
        # rank, no amount of C-R/C-W work upstream can show up.
        # PARITY IS DEFINED RELATIVE TO A SCORING POLICY, so it is gated on the
        # policy actually in force (codex P2). `seed * w` is what the 1-hop leg
        # returns only on the seed-score branch with no provenance penalty —
        # which is prod (`NOUS_GRAPH_NEIGHBOR_SEED_SCORE_ENABLED=true`,
        # `NOUS_GRAPH_INFERRED_EDGE_PENALTY=1.0`). Measured at seed 0.8 / w 0.9:
        #
        #   seed_score=T, penalty=1.0 (prod)  1-hop 0.7200  spreading 0.7200  parity
        #   seed_score=F                      1-hop 0.6300  spreading 0.7200  PROMOTION
        #   penalty=0.7 (F065 on)             1-hop 0.5040  spreading 0.7200  PROMOTION
        #
        # Ungated, the C-S arm would measure parity, a mild promotion, or a large
        # one depending on two unrelated settings — so it could not attribute its
        # own result. The penalty cannot be mirrored onto a spreading row instead:
        # an activation composes several edges of mixed provenance, so there is no
        # single `extraction_method` to price. When the policy does not match, the
        # flag goes INERT (today's scoring) rather than silently promoting.
        #
        # WHY NO PER-SEED PROVENANCE (codex P2 #2). Spreading is seeded by
        # decisions AND heart facts, and the Stage 4 1-hop fallback expands only
        # `decision_results` — so a fact-seeded row has no Stage 4 counterpart.
        # But it does have an equivalent: Path A (Stage 2b) expands fact seeds and
        # scores them through this same `_score_memory_neighbor` seed-score branch.
        # Both equivalents therefore compute `seed * w` — measured 0.7200 each at
        # seed 0.8 / w 0.9 — so the parity TARGET is identical whichever seed won
        # the path, and a uniform correction is exact for both. That is what makes
        # it safe that the CTE does not retain the winning seed's origin.
        # `test_both_equivalent_legs_share_one_formula` pins the coincidence, so
        # if Path A's scoring ever diverges from the 1-hop leg's, this argument
        # fails loudly instead of silently.
        # Caveat: with `heart_graph_all_types_enabled=false` (config default, but
        # `true` in prod) Path A does not run, so a fact-seeded row has no live
        # equivalent leg at all. NOT gated on it — that would also disable the
        # well-defined decision-origin case for no benefit.
        if (
            getattr(settings, "spreading_score_depth1_parity", False)
            and getattr(settings, "graph_neighbor_seed_score_enabled", False)
            and float(getattr(settings, "graph_inferred_edge_penalty", 1.0)) >= 1.0
        ):
            sa_decay = float(getattr(settings, "spreading_activation_decay", 0.5))
            if sa_decay > 0.0:
                return min(1.0, base_score / sa_decay)
        return base_score * decay
    method = neighbor.extraction_method or "heuristic"
    penalty = settings.graph_inferred_edge_penalty if method == "inferred" else 1.0
    return base_score * decay * penalty


def _heart_graph_to_pipeline(
    heart_graph: list["NeighborResult"], settings: "Settings"
) -> list[PipelineResult]:
    return [
        PipelineResult(
            id=n.id,
            type="decision",  # Only decision neighbors are appended at this stage
            description=n.description,
            # Plan 1.2: shared Path-A scorer — seed×edge×penalty when the
            # seed-score flag is on and Stage 2 threaded seed_score; exact
            # legacy edge×decay×penalty otherwise.
            score=_score_memory_neighbor(n, settings),
            source="graph_expanded",
            edge_relation=n.edge_relation,
            # Stage origin tag — the formatter uses this to bucket
            # graph_expanded results into the "Graph-Connected Decisions"
            # (heart-side) vs "Brain Decisions" (brain-side) sections
            # without relying on positional inference. Required because
            # ``rerank_by_score`` can globally re-sort the result list,
            # which would otherwise break the position-based heuristic.
            metadata={"stage_origin": "heart_graph"},
        )
        for n in heart_graph
    ]


def _score_memory_neighbor(n: "NeighborResult", settings: "Settings") -> float:
    """Composed Path-A neighbor score.

    Shared by Stage 2b's duplicate path-selection and the final scoring below, so the
    two never diverge. Seed-score fix (eval-gated): a neighbor inherits its seed's
    retrieval score discounted by edge confidence, putting it on the candidate's scale
    so a strong-seed+strong-edge neighbor can clear the top-k cutline that
    edge_weight*decay (ceiling ~0.70) structurally cannot. Falls back to the legacy
    formula when the flag is off or the seed_score wasn't threaded.

    F106: in both branches the score is then multiplied by the neighbour's
    ``query_gate_factor`` (Stage 2b's associative query gate; None is neutral)
    and, for a neighbour reached through an associative edge, by
    ``graph_associative_edge_multiplier``. Both are skipped at their neutral
    values, so the result is then exactly today's.
    """
    if getattr(settings, "graph_neighbor_seed_score_enabled", False) and n.seed_score is not None:
        penalty = (
            settings.graph_inferred_edge_penalty
            if (n.extraction_method or "heuristic") == "inferred"
            else 1.0
        )
        # Clamp the edge term at 1.0 — graph_edges.weight has no DB CHECK,
        # so a >1 edge would push a seed-scored neighbor above the
        # direct-hit scale, reintroducing the inflation plan 1.2 removes
        # (codex PR #558 P2; mirrors the spreading-CTE clamp).
        score = n.seed_score * min(n.edge_weight, 1.0) * penalty
    else:
        score = _f065_provenance_penalty(n, n.edge_weight, settings.graph_recall_decay, settings)
    gate = getattr(n, "query_gate_factor", None)
    if gate is not None:
        score *= gate
    mult = float(getattr(settings, "graph_associative_edge_multiplier", 1.0))
    if mult != 1.0 and is_associative(n.edge_relation, n.extraction_method):
        score *= mult
    return score


def _heart_graph_memory_to_pipeline(
    memory_neighbors: list["NeighborResult"], settings: "Settings"
) -> list[PipelineResult]:
    """Path A: non-decision graph-neighbor results.

    Carries the neighbor's actual ``node_type`` (fact/episode/chunk/procedure)
    so the formatter and downstream scorers can route them like any other
    memory candidate. Scoring uses the same decay + F065 provenance penalty
    pattern as the decision-neighbor path.
    """
    return [
        PipelineResult(
            id=n.id,
            type=n.node_type,
            description=n.description,
            score=_score_memory_neighbor(n, settings),
            source="graph_expanded",
            edge_relation=n.edge_relation,
            metadata={"stage_origin": "heart_graph_memory"},
        )
        for n in memory_neighbors
    ]


def _decisions_to_pipeline(
    decisions: list["DecisionSummary"],
) -> list[PipelineResult]:
    return [
        PipelineResult(
            id=d.id,
            type="decision",
            description=d.description,
            # Preserve original score (incl. None) inside metadata so the
            # formatter can reproduce the truthy-elision behavior. The
            # top-level ``score`` is normalized to 0.0 for None for callers
            # that need a numeric (e.g., the eval harness).
            score=d.score if d.score is not None else 0.0,
            source="brain",
            metadata={
                "category": d.category,
                "stakes": d.stakes,
                "confidence": d.confidence,
                "raw_score": d.score,
                **({"basis_warning": warning} if (warning := basis_warning(d)) else {}),
                # F079 P1: surface the abstract pattern so recall_deep delivers it
                # (it's on DecisionSummary but was previously dropped by the formatter).
                "pattern": d.pattern,
                # 2026-07-27: recall_deep rendered decisions with no outcome at
                # all, so a superseded/failed decision reached the LLM unlabeled
                # (the pre-turn "## Related Decisions" section has always shown
                # it). Demotion sinks those rows; this labels the ones that
                # still surface.
                "outcome": d.outcome,
            },
        )
        for d in decisions
    ]


def _graph_expanded_to_pipeline(
    graph_expanded: list["NeighborResult"], settings: "Settings"
) -> list[PipelineResult]:
    return [
        PipelineResult(
            id=n.id,
            type=n.node_type,  # type: ignore[arg-type]
            description=n.description,
            # Plan 1.2: shared Path-A scorer. 1-hop rows (Stage 4 threads
            # seed_score=dec.score) score seed×edge×penalty under the flag;
            # spreading rows keep seed_score=None by design (their activation
            # already composes the seed per hop, bounded by the MAX
            # aggregation) and fall through to the legacy activation×decay.
            score=_score_memory_neighbor(n, settings),
            source=(
                "spreading_activation"
                if n.edge_relation == "spreading_activation"
                else "graph_expanded"
            ),
            edge_relation=n.edge_relation,
            # Stage origin tag — companion to _heart_graph_to_pipeline.
            # DECISION expansion results render under "Brain Decisions".
            # Non-decision nodes (facts/episodes/chunks/procedures reached
            # by spreading — common with heart fact seeds) route to the
            # typed Heart Memory section like Path A neighbors, instead of
            # being mislabeled as decisions (codex P2 round 3, PR #556).
            # Keeping this metadata in sync with the formatter's bucketing
            # logic is what makes the output stable under
            # ``rerank_by_score``.
            metadata={
                "stage_origin": (
                    "brain_graph"
                    if n.node_type == "decision"
                    else "heart_graph_memory"
                )
            },
        )
        for n in graph_expanded
    ]


def _recency_key(meta: dict) -> tuple[date | None, str]:
    """Return ``(comparable_date_or_None, "YYYY-MM" label)``. EVENT_DATE ONLY.

    ``event_date`` reaches metadata as a date-only ``"YYYY-MM-DD"`` string
    (``heart.py`` calls ``.isoformat()`` on a ``date``). Parse with
    ``date.fromisoformat`` wrapped in try/except so a malformed/None/non-str
    value FAILS OPEN to ``(None, "")`` — a no-op for that fact, NOT a crash.
    Without this, one bad event_date would take down every recall_deep call
    while the flag is on.

    Returns ``(None, "")`` when event_date is absent/None/unparseable. The
    caller treats a None date as unresolvable => no-op: a pair conflicts ONLY
    when BOTH keys are non-None AND differ. Label is month-granular for
    display. NO created_at, NO list-index fallback.
    """
    raw = meta.get("event_date")
    try:
        parsed = date.fromisoformat(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError, AttributeError):
        return (None, "")
    return (parsed, parsed.strftime("%Y-%m"))


def _stated_at(meta: dict, mentioned_first: bool = False) -> datetime | None:
    """When the fact was stated (``metadata["learned_at"]``, an ISO string), or None.

    ``mentioned_first`` (temporal_resolver_intervals_enabled) reads ``COALESCE(mentioned_at, learned_at)``.
    Fails open like ``_recency_key``: absent/None/unparseable is None. A naive
    value is read as UTC so two values always compare.
    """
    raw = (meta.get("mentioned_at") if mentioned_first else None) or meta.get("learned_at")
    try:
        parsed = datetime.fromisoformat(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _interval(meta: dict) -> Interval:
    """A fact's ``(valid_from, valid_to)`` from its metadata; an absent or unparseable value is None."""
    return Interval(as_date(meta.get("valid_from")), as_date(meta.get("valid_to")))


def _month_label(meta: dict, intervals: bool) -> str:
    """The ``YYYY-MM`` of a recency tag: from ``valid_from`` under temporal_resolver_intervals_enabled, else
    from ``event_date``."""
    start = _interval(meta)[0] if intervals else None
    return start.strftime("%Y-%m") if start is not None else _recency_key(meta)[1]


def _resolve_recency_conflicts(
    results: list[PipelineResult],
    settings: "Settings",
    *,
    stale_penalty: float = 0.3,  # mirrors apply_supersession_filter penalty
) -> list[PipelineResult]:
    """Annotate + down-rank same-subject conflicting facts.

    Scope: ``type == "fact"`` only (chunks/episodes/decisions have no
    subject+event_date). A pair contributes to the status map ONLY when BOTH
    facts have a non-None, DIFFERING event_date; else no-op. The fact STATED
    later (``learned_at``) is current; event_date orders only a pair without
    two distinct statement times, and gives the ``[current]``/``[superseded]``
    tag its month. Frozen ``PipelineResult`` => rebuild via ``dataclasses.replace``.
    Sets ``metadata["recency_status"] = "current"|"superseded"`` and
    ``metadata["recency_date"] = "YYYY-MM"``. Down-ranks superseded by
    ``*stale_penalty`` (NOT deleted). The inline annotation is the only live
    ORDERING signal in default prod + BEAM (the down-rank re-sorts only when
    ``rerank_by_score=True``, which is False in recall_deep's default config
    AND in BEAM). The deflated score IS still printed by the formatter
    (cosmetic; nothing downstream re-reads it).
    """
    floor = float(getattr(settings, "recency_resolver_similarity_floor", 0.55))
    intervals = getattr(settings, "temporal_resolver_intervals_enabled", False) is True

    # Group facts by normalized non-empty subject. subject is a real
    # ``str | None`` (heart.py forwards None verbatim), so ``(x or "")`` is
    # REQUIRED — ``meta.get("subject", "")`` returns the present None and
    # None.strip() raises. Skip empty-subject facts before grouping.
    groups: dict[str, list[PipelineResult]] = {}
    for r in results:
        if r.type != "fact":
            continue
        subj = (r.metadata.get("subject") or "").strip().lower()
        if not subj:
            continue
        groups.setdefault(subj, []).append(r)

    # status_map: id -> (status, "YYYY-MM"). "superseded" wins on conflict.
    status_map: dict[UUID, tuple[str, str]] = {}

    def _mark(rid: UUID, status: str, month: str) -> None:
        if status_map.get(rid, ("",))[0] == "superseded":
            return  # already superseded by some newer value — sticky
        status_map[rid] = (status, month)

    for members in groups.values():
        if len(members) < 2:
            continue
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = members[i], members[j]
                # Gate 2: not identical (never trigger on restatement).
                if a.description.strip() == b.description.strip():
                    continue
                # Gate 3: conflict signal — strong (contradicts edge) OR
                # cheap difflib overlap fallback.
                strong = (b.id in a.contradicts) or (a.id in b.contradicts)
                if not strong:
                    ratio = difflib.SequenceMatcher(
                        None, a.description, b.description
                    ).ratio()
                    if ratio < floor:
                        continue
                # Intervals: when a span or state is involved, the one that
                # starts later while overlapping is current; facts that do not
                # overlap coexist (no tag). Two points keep the rule below.
                if intervals:
                    ia, ib = _interval(a.metadata), _interval(b.metadata)
                    if ia[0] is not None and ib[0] is not None and not (ia[0] == ia[1] and ib[0] == ib[1]):
                        relation = interval_relation(ia, ib)
                        if relation not in ("new_later", "old_later"):
                            continue
                        newer, older = (b, a) if relation == "new_later" else (a, b)
                        _mark(newer.id, "current", "")
                        _mark(older.id, "superseded", "")
                        continue
                # Gate 4: both event_dates present AND differing.
                ka, _ = _recency_key(a.metadata)
                kb, _ = _recency_key(b.metadata)
                if intervals:  # a one-day interval is a point even without an event_date
                    ka, kb = _interval(a.metadata)[0] or ka, _interval(b.metadata)[0] or kb
                if ka is None or kb is None or ka == kb:
                    continue
                # Resolve: the fact stated later is current, since a
                # correction can move an event EARLIER. event_date decides
                # only a pair without two distinct statement times (facts
                # stored in one transaction share learned_at).
                sa, sb = _stated_at(a.metadata, intervals), _stated_at(b.metadata, intervals)
                a_newer = sa > sb if sa is not None and sb is not None and sa != sb else ka > kb
                newer, older = (a, b) if a_newer else (b, a)
                _mark(newer.id, "current", newer.metadata.get("recency_date", ""))
                _mark(older.id, "superseded", "")

    if not status_map:
        return results

    # Recompute the YYYY-MM label per id from its own event_date (the _mark
    # above stored "" for the month; fill it here from the fact's own date so
    # the label always matches the fact it annotates).
    rebuilt: list[PipelineResult] = []
    for r in results:
        entry = status_map.get(r.id)
        if entry is None:
            rebuilt.append(r)
            continue
        status, _ = entry
        month = _month_label(r.metadata, intervals)
        new_meta = {**r.metadata, "recency_status": status, "recency_date": month}
        if status == "superseded":
            rebuilt.append(
                replace(r, metadata=new_meta, score=(r.score or 0.0) * stale_penalty)
            )
        else:
            rebuilt.append(replace(r, metadata=new_meta))
    return rebuilt


def _attach_contradictions(
    results: list[PipelineResult],
    contradictions: list[tuple[UUID, str, UUID, str]],
) -> None:
    """Mutate contradicts lists on matching PipelineResults.

    PipelineResult is frozen, so we rebuild each affected entry in-place via
    index replacement. For a typical query this touches <=5 results.
    """
    by_id: dict[UUID, list[int]] = {}
    for idx, r in enumerate(results):
        by_id.setdefault(r.id, []).append(idx)

    for src_id, _src_type, tgt_id, _tgt_type in contradictions:
        for idx in by_id.get(src_id, []):
            cur = results[idx]
            new_contradicts = [*cur.contradicts, tgt_id]
            results[idx] = PipelineResult(
                id=cur.id,
                type=cur.type,
                description=cur.description,
                score=cur.score,
                source=cur.source,
                edge_relation=cur.edge_relation,
                contradicts=new_contradicts,
                metadata=cur.metadata,
            )
