"""Settings to UI, Phase 2 batch 3 "Sleep and memory upkeep": the card and group shape of its rows, each key's parent
checked against the code that reads it, its range, its env doc row, and a read spy that runs the sleep passes, the live
linkers and the learners on real components and asserts each live key is read on a run after start, and not with a
parent off. The spy cannot tell a key read on every run from one read on the first run and cached; that is left to the
AST scan of the gate. Every key is also saved and reset through the real store by the parametrised tests of
``test_settings_store.py``. Only field names and plain values are asserted. Each test names the mutant it kills."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from nous.autonomy import registry
from nous.config import Settings

RESTART_3 = frozenset(
    {
        "cross_type_linking_enabled",
        "graph_backfill_enabled",
        "procedure_learning_enabled",
        "job_lessons_enabled",
        "rubric_enabled",
        "rubric_outcome_detection_enabled",
    }
)
KEYS_3 = RESTART_3 | frozenset(
    {
        "sleep_check_interval",
        "stale_scan_age_days",
        "dead_edge_pruning_enabled",
        "dead_edge_pruning_max_per_cycle",
        "graph_prune_keep_history_enabled",
        "sleep_reflection_hours",
        "sleep_reflection_summary_chars",
        "sleep_contradiction_fact_chars",
        "cluster_consolidation_min_facts",
        "cluster_consolidation_max_facts",
        "cluster_refusal_ttl_days",
        "cross_type_threshold",
        "cross_type_same_threshold",
        "cross_type_link_min_content_chars",
        "graph_link_candidate_window_days",
        "graph_backfill_max_facts",
        "graph_backfill_max_decisions",
        "graph_backfill_max_episodes",
        "graph_backfill_max_procedures",
        "graph_backfill_min_cosine",
        "ce_backfill_enabled",
        "ce_backfill_top_k",
        "ce_backfill_min_score",
        "ce_backfill_min_content_chars",
        "ce_backfill_min_decision_chars",
        "ce_backfill_threshold_fact_fact",
        "ce_backfill_threshold_fact_decision",
        "ce_backfill_threshold_fact_episode",
        "ce_backfill_threshold_decision_decision",
        "ce_backfill_threshold_episode_episode",
        "ce_backfill_threshold_procedure_any",
        "comention_linking_enabled",
        "comention_weight",
        "comention_max_edges_per_node",
        "comention_min_entity_chars",
        "comention_max_degree",
        "comention_max_facts_per_cycle",
        "comention_v2_enabled",
        "comention_index_max_facts",
        "comention_v2_max_degree",
        "comention_min_cosine",
        "comention_prune_max_per_cycle",
        "cooccurrence_linking_enabled",
        "cooccurrence_weight",
        "cooccurrence_max_episodes_per_cycle",
        "cooccurrence_max_episode_facts",
        "cooccurrence_v2_enabled",
        "cooccurrence_min_cosine",
        "cooccurrence_ordinal_window",
        "cooccurrence_max_edges_per_fact",
        "cooccurrence_prune_max_per_cycle",
        "chunk_consolidation_enabled",
        "graph_backfill_max_chunks",
        "graph_threshold_chunk_fact",
        "graph_threshold_chunk_chunk_intra",
        "graph_threshold_fact_fact",
        "graph_threshold_fact_decision",
        "graph_threshold_fact_episode",
        "graph_threshold_decision_decision",
        "graph_threshold_episode_episode",
        "graph_threshold_procedure_any",
        "procedure_cluster_min_size",
        "procedure_similarity_threshold",
        "procedure_episode_similarity",
        "procedure_success_rate_min",
        "procedure_recency_days",
        "procedure_max_per_sleep",
        "procedure_staleness_days",
        "procedure_weakness_threshold",
        "procedure_monitor_trigger_count",
        "procedure_max_per_session",
        "job_lessons_per_sleep",
        "procedure_outcome_attribution_enabled",
        "rubric_evolution_enabled",
        "rubric_min_episodes_for_correlation",
        "rubric_weight_change_cap",
        "rubric_max_versions_per_week",
    }
)
UPKEEP_GROUPS = ("Sleep cycle", "Linking memories", "Learning from experience")
# Server settings only; the reason of each is in the registry's comment above the card.
DEFERRED = (
    "stale_scan_excluded_categories",
    "intention_calibration_enabled",
    "consolidation_audit_enabled",
    "consolidation_audit_retention_days",
    "consolidation_audit_max_inflight",
    "job_fixes_enabled",
    "rubric_outcome_model",
    "rubric_min_dimensions",
    "rubric_max_dimensions",
    "graph_backfill_max_chunks_cross_episode",
    "graph_threshold_chunk_fact_cross",
    "graph_threshold_chunk_chunk_cross",
    "procedure_embed_evidence",
)

PARENTS = {  # every row of the card, as the readers were checked
    "sleep_timeout": (),
    "sleep_check_interval": (),
    "stale_scan_age_days": (),
    "dead_edge_pruning_enabled": (),
    "dead_edge_pruning_max_per_cycle": ("dead_edge_pruning_enabled",),
    "graph_prune_keep_history_enabled": ("dead_edge_pruning_enabled",),
    "sleep_reflection_hours": (),
    "sleep_reflection_summary_chars": (),
    "sleep_contradiction_fact_chars": (),
    "cluster_consolidation_min_facts": (),
    "cluster_consolidation_max_facts": (),
    "cluster_refusal_ttl_days": (),
    "cross_type_linking_enabled": (),
    "cross_type_threshold": ("cross_type_linking_enabled",),
    "cross_type_same_threshold": ("cross_type_linking_enabled",),
    "cross_type_link_min_content_chars": ("cross_type_linking_enabled",),
    "graph_link_candidate_window_days": ("cross_type_linking_enabled",),
    "graph_backfill_enabled": (),
    "graph_backfill_max_facts": ("graph_backfill_enabled",),
    "graph_backfill_max_decisions": ("graph_backfill_enabled",),
    "graph_backfill_max_episodes": ("graph_backfill_enabled",),
    "graph_backfill_max_procedures": ("graph_backfill_enabled",),
    "graph_backfill_min_cosine": ("graph_backfill_enabled",),
    "ce_backfill_enabled": ("graph_backfill_enabled",),
    "ce_backfill_top_k": ("ce_backfill_enabled",),
    "ce_backfill_min_score": ("ce_backfill_enabled",),
    "ce_backfill_min_content_chars": ("ce_backfill_enabled",),
    "ce_backfill_min_decision_chars": ("ce_backfill_enabled",),
    "ce_backfill_threshold_fact_fact": ("ce_backfill_enabled",),
    "ce_backfill_threshold_fact_decision": ("ce_backfill_enabled",),
    "ce_backfill_threshold_fact_episode": ("ce_backfill_enabled",),
    "ce_backfill_threshold_decision_decision": ("ce_backfill_enabled",),
    "ce_backfill_threshold_episode_episode": ("ce_backfill_enabled",),
    "ce_backfill_threshold_procedure_any": ("ce_backfill_enabled",),
    "comention_linking_enabled": ("graph_backfill_enabled",),
    "comention_weight": ("comention_linking_enabled",),
    "comention_max_edges_per_node": ("comention_linking_enabled",),
    "comention_min_entity_chars": ("comention_linking_enabled",),
    "comention_max_degree": ("comention_linking_enabled",),
    "comention_max_facts_per_cycle": ("comention_linking_enabled",),
    "comention_v2_enabled": ("comention_linking_enabled",),
    "comention_index_max_facts": ("comention_linking_enabled", "comention_v2_enabled"),
    "comention_v2_max_degree": ("comention_linking_enabled", "comention_v2_enabled"),
    "comention_min_cosine": ("comention_linking_enabled", "comention_v2_enabled"),
    "comention_prune_max_per_cycle": ("comention_linking_enabled", "comention_v2_enabled"),
    "cooccurrence_linking_enabled": ("graph_backfill_enabled",),
    "cooccurrence_weight": ("cooccurrence_linking_enabled",),
    "cooccurrence_max_episodes_per_cycle": ("cooccurrence_linking_enabled",),
    "cooccurrence_max_episode_facts": ("cooccurrence_linking_enabled",),
    "cooccurrence_v2_enabled": ("cooccurrence_linking_enabled",),
    "cooccurrence_min_cosine": ("cooccurrence_linking_enabled", "cooccurrence_v2_enabled"),
    "cooccurrence_ordinal_window": ("cooccurrence_linking_enabled", "cooccurrence_v2_enabled"),
    "cooccurrence_max_edges_per_fact": ("cooccurrence_linking_enabled", "cooccurrence_v2_enabled"),
    "cooccurrence_prune_max_per_cycle": ("cooccurrence_linking_enabled", "cooccurrence_v2_enabled"),
    "chunk_consolidation_enabled": ("graph_backfill_enabled",),
    "graph_backfill_max_chunks": ("chunk_consolidation_enabled",),
    "graph_threshold_chunk_fact": ("chunk_consolidation_enabled",),
    "graph_threshold_chunk_chunk_intra": ("chunk_consolidation_enabled",),
    "graph_threshold_fact_fact": ("graph_backfill_enabled",),
    "graph_threshold_fact_decision": (),
    "graph_threshold_fact_episode": (),
    "graph_threshold_decision_decision": ("graph_backfill_enabled",),
    "graph_threshold_episode_episode": (),
    "graph_threshold_procedure_any": (),
    "procedure_learning_enabled": (),
    "procedure_cluster_min_size": ("procedure_learning_enabled",),
    "procedure_similarity_threshold": ("procedure_learning_enabled",),
    "procedure_episode_similarity": ("procedure_learning_enabled",),
    "procedure_success_rate_min": ("procedure_learning_enabled",),
    "procedure_recency_days": ("procedure_learning_enabled",),
    "procedure_max_per_sleep": ("procedure_learning_enabled",),
    "procedure_staleness_days": ("procedure_learning_enabled",),
    "procedure_weakness_threshold": ("procedure_learning_enabled",),
    "procedure_monitor_trigger_count": ("procedure_learning_enabled",),
    "procedure_max_per_session": ("procedure_learning_enabled",),
    "job_lessons_enabled": ("procedure_learning_enabled",),
    "job_lessons_per_sleep": ("job_lessons_enabled",),
    "procedure_outcome_attribution_enabled": (),
    "rubric_enabled": (),
    "rubric_evolution_enabled": ("rubric_enabled",),
    "rubric_min_episodes_for_correlation": ("rubric_evolution_enabled",),
    "rubric_weight_change_cap": ("rubric_evolution_enabled",),
    "rubric_max_versions_per_week": ("rubric_evolution_enabled",),
    "rubric_outcome_detection_enabled": (),
}
BOUNDS = {  # every row of the card with a range
    "sleep_timeout": (900, 604800),
    "sleep_check_interval": (5, 3600),
    "stale_scan_age_days": (30, 3650),
    "dead_edge_pruning_max_per_cycle": (1, 100000),
    "sleep_reflection_hours": (1, 720),
    "sleep_reflection_summary_chars": (50, 5000),
    "sleep_contradiction_fact_chars": (100, 4000),
    "cluster_consolidation_min_facts": (2, 10),
    "cluster_consolidation_max_facts": (10, 20),
    "cluster_refusal_ttl_days": (0, 365),
    "cross_type_threshold": (0.3, 1.0),
    "cross_type_same_threshold": (0.3, 1.0),
    "cross_type_link_min_content_chars": (0, 1000),
    "graph_link_candidate_window_days": (0, 3650),
    "graph_backfill_max_facts": (1, 1000),
    "graph_backfill_max_decisions": (1, 1000),
    "graph_backfill_max_episodes": (1, 1000),
    "graph_backfill_max_procedures": (1, 1000),
    "graph_backfill_min_cosine": (0.0, 1.0),
    "ce_backfill_top_k": (1, 10),
    "ce_backfill_min_score": (0.0, 1.0),
    "ce_backfill_min_content_chars": (0, 2000),
    "ce_backfill_min_decision_chars": (0, 2000),
    "ce_backfill_threshold_fact_fact": (0.2, 1.0),
    "ce_backfill_threshold_fact_decision": (0.2, 1.0),
    "ce_backfill_threshold_fact_episode": (0.2, 1.0),
    "ce_backfill_threshold_decision_decision": (0.2, 1.0),
    "ce_backfill_threshold_episode_episode": (0.2, 1.0),
    "ce_backfill_threshold_procedure_any": (0.2, 1.0),
    "comention_weight": (0.0, 1.0),
    "comention_max_edges_per_node": (1, 50),
    "comention_min_entity_chars": (1, 100),
    "comention_max_degree": (2, 100),
    "comention_max_facts_per_cycle": (1, 200000),
    "comention_index_max_facts": (100, 200000),
    "comention_v2_max_degree": (2, 1000),
    "comention_min_cosine": (0.0, 1.0),
    "comention_prune_max_per_cycle": (0, 100000),
    "cooccurrence_weight": (0.0, 1.0),
    "cooccurrence_max_episodes_per_cycle": (1, 100000),
    "cooccurrence_max_episode_facts": (2, 30),
    "cooccurrence_min_cosine": (0.0, 1.0),
    "cooccurrence_ordinal_window": (0, 100),
    "cooccurrence_max_edges_per_fact": (1, 200),
    "cooccurrence_prune_max_per_cycle": (0, 100000),
    "graph_backfill_max_chunks": (1, 1000),
    "graph_threshold_chunk_fact": (0.3, 1.0),
    "graph_threshold_chunk_chunk_intra": (0.3, 1.0),
    "graph_threshold_fact_fact": (0.3, 1.0),
    "graph_threshold_fact_decision": (0.3, 1.0),
    "graph_threshold_fact_episode": (0.3, 1.0),
    "graph_threshold_decision_decision": (0.3, 1.0),
    "graph_threshold_episode_episode": (0.3, 1.0),
    "graph_threshold_procedure_any": (0.3, 1.0),
    "procedure_cluster_min_size": (2, 50),
    "procedure_similarity_threshold": (0.5, 1.0),
    "procedure_episode_similarity": (0.5, 1.0),
    "procedure_success_rate_min": (0.5, 1.0),
    "procedure_recency_days": (1, 3650),
    "procedure_max_per_sleep": (1, 10),
    "procedure_staleness_days": (7, 3650),
    "procedure_weakness_threshold": (0.0, 0.6),
    "procedure_monitor_trigger_count": (1, 50),
    "procedure_max_per_session": (0, 5),
    "job_lessons_per_sleep": (0, 5),
    "rubric_min_episodes_for_correlation": (5, 10000),
    "rubric_weight_change_cap": (0.0, 0.3),
    "rubric_max_versions_per_week": (1, 7),
}

by = registry.setting_by_key


@pytest.fixture(scope="module")
def found():
    from tests.settings_reads import scan

    return scan()


def _funcs(found, key: str) -> set[tuple[str, str]]:
    return {(r.file, r.func) for r in found.reads if r.field == key}


# ---- shape ---------------------------------------------------------------------------------------------------------


def test_the_card_holds_this_batchs_keys_in_its_three_groups_and_six_wait_for_a_restart():
    # mutant: a key left out, put in another card, or marked to apply at once although its reader copies it at start
    assert len(KEYS_3) == 83 and len(RESTART_3) == 6
    for key in KEYS_3:
        row = by(key)
        assert row is not None, key
        assert row.card == registry.UPKEEP, key
        assert (row.applies == "restart") is (key in RESTART_3), key
    rows = [r for r in registry.SETTINGS if r.card == registry.UPKEEP]
    assert {r.key for r in rows} == KEYS_3 | {"sleep_timeout"}
    assert tuple(dict.fromkeys(r.group for r in rows)) == UPKEEP_GROUPS
    for key in DEFERRED:
        assert key in Settings.model_fields and by(key) is None, key


def test_the_help_of_every_row_is_one_short_plain_sentence():
    # mutant: a developer note (feature number, spec, calibration) shown as help
    for key in KEYS_3:
        text = Settings.model_fields[key].description or ""
        assert 20 <= len(text) <= 200, (key, len(text))
        assert not re.search(
            r"\bF\d{2,3}\b|\bPR \d|Phase|codex|NOUS_|\bspec\b|\bCALIBRATION\b|\d{4}-\d\d-\d\d|_", text
        ), key


def test_every_row_has_an_env_doc_row_that_points_at_the_screen():
    # mutant: a key on the screen whose env doc row does not say so, or a restart row that does not say it waits
    doc = (Path(__file__).resolve().parents[1] / "docs/reference/environment-variables.md").read_text(encoding="utf-8")
    lines = doc.splitlines()
    for key in KEYS_3:
        alias = Settings.model_fields[key].validation_alias
        env = alias if isinstance(alias, str) else f"NOUS_{key.upper()}"
        (line,) = [x for x in lines if x.startswith(f"| `{env}` |")]
        row = by(key)
        assert f"Also on the dashboard (Settings > {row.card} > {row.group})" in line, key
        assert ("applies after a restart" in line) is (key in RESTART_3), key


# ---- parents and ranges against the code that reads them ----------------------------------------------------------


def test_every_live_key_is_read_where_it_is_used_and_every_restart_key_at_start(found):
    # mutant: a dead control (no reader at use), or a restart row nothing reads at start
    for key in KEYS_3 - RESTART_3:
        assert [r for r in found.reads if r.field == key and not r.start], key
    for key in RESTART_3:
        assert [r for r in found.reads if r.field == key and r.start], key


def test_the_deferred_keys_hold_their_reason(found):
    # mutant: a deferred key registered although nothing in the app reads it, or a script-only key put on the screen
    for key in ("rubric_min_dimensions", "rubric_max_dimensions"):
        callers = {r.func for r in found.reads if r.field == key}
        assert callers <= {"RubricEvolver.execute_split", "RubricEvolver.execute_merge"}, key
    src = "".join(p.read_text(encoding="utf-8") for p in (Path(__file__).resolve().parents[1] / "nous").rglob("*.py"))
    assert not re.search(r"\.execute_(split|merge)\(", src)
    assert "backfill_orphan_chunks_cross_episode(" not in src.replace("def backfill_orphan_chunks_cross_episode(", "")
    # the cross-conversation piece thresholds are read only by the pass the Recall card's switch gates
    for key in ("graph_threshold_chunk_fact_cross", "graph_threshold_chunk_chunk_cross"):
        assert {func for _, func in _funcs(found, key)} == {"GraphDensifier._cross_episode_pass"}, key
    assert registry.setting_by_key("chunk_cross_episode_live_enabled").card == registry.RECALL
    # the evidence mode shapes stored procedure embeddings, which only the re-embed script rebuilds
    script = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "reembed_write_quality.py"
    assert "procedure_embed_evidence" in script.read_text(encoding="utf-8")


def test_the_parents_hold_against_their_readers(found):
    # mutant: a parent dropped, added or swapped on any row of the card
    assert {r.key: r.depends_on for r in registry.SETTINGS if r.card == registry.UPKEEP} == PARENTS
    # mutant: each is a parent that was wrong against the reader (see the comment on each)
    # outcome attribution is read in post_turn for any recalled procedure, learner or not
    assert by("procedure_outcome_attribution_enabled").depends_on == ()
    assert _funcs(found, "procedure_outcome_attribution_enabled") == {
        ("nous/cognitive/layer.py", "CognitiveLayer.post_turn")
    }
    # the strict thresholds are also read by the live linkers (decision, episode and procedure), with backfill off
    for key in ("graph_threshold_fact_decision", "graph_threshold_episode_episode", "graph_threshold_procedure_any"):
        assert by(key).depends_on == ()
        assert any(not file.startswith("nous/brain/graph_densifier") for file, _ in _funcs(found, key)), key
    # the other two only by the densifier
    for key in ("graph_threshold_fact_fact", "graph_threshold_decision_decision"):
        assert by(key).depends_on == ("graph_backfill_enabled",), key
        assert {file for file, _ in _funcs(found, key)} == {"nous/brain/graph_densifier.py"}, key
    # every pass of the densifier runs inside its backfill cycle, which the sleep phase runs only with backfill on
    for key in (
        "ce_backfill_enabled",
        "comention_linking_enabled",
        "cooccurrence_linking_enabled",
        "chunk_consolidation_enabled",
        "graph_backfill_min_cosine",
    ):
        assert by(key).depends_on == ("graph_backfill_enabled",), key
    # the improved linkers' knobs are read only in their v2 planners
    for key in (
        "comention_index_max_facts",
        "comention_v2_max_degree",
        "comention_min_cosine",
        "comention_prune_max_per_cycle",
    ):
        assert by(key).depends_on == ("comention_linking_enabled", "comention_v2_enabled"), key
        assert _funcs(found, key) == {("nous/brain/graph_densifier.py", "GraphDensifier._plan_comention_v2")}, key
    for key in (
        "cooccurrence_min_cosine",
        "cooccurrence_ordinal_window",
        "cooccurrence_max_edges_per_fact",
        "cooccurrence_prune_max_per_cycle",
    ):
        assert by(key).depends_on == ("cooccurrence_linking_enabled", "cooccurrence_v2_enabled"), key
        assert _funcs(found, key) == {("nous/brain/graph_densifier.py", "GraphDensifier._plan_cooccurrence_v2")}, key
    # the rubric knobs are read after the evolution switch's early return
    for key in ("rubric_min_episodes_for_correlation", "rubric_weight_change_cap", "rubric_max_versions_per_week"):
        assert by(key).depends_on == ("rubric_evolution_enabled",), key
    # job lessons are wired only beside the procedure learner
    assert by("job_lessons_enabled").depends_on == ("procedure_learning_enabled",)
    # both readers of the window sit behind the save-time linking switch
    assert by("graph_link_candidate_window_days").depends_on == ("cross_type_linking_enabled",)


def test_the_ranges_keep_the_readers_working():
    # mutant: any bound of the card moved
    assert {
        r.key: (r.low, r.high) for r in registry.SETTINGS if r.card == registry.UPKEEP and r.low is not None
    } == BOUNDS
    # mutant: a range that lets the merged group's floor pass its ceiling, a busy idle loop, or a one-fact procedure
    assert by("cluster_consolidation_min_facts").high <= by("cluster_consolidation_max_facts").low
    assert by("cluster_consolidation_min_facts").low >= 2 and by("procedure_cluster_min_size").low >= 2
    assert by("sleep_check_interval").low >= 5
    # mutant: a floor that lets one slip sleep on every pause, review every procedure daily, or link unrelated memories
    assert by("sleep_timeout").low >= 900 and by("procedure_staleness_days").low >= 7
    for row in registry.SETTINGS:
        if row.key.startswith(("graph_threshold_", "cross_type_threshold", "cross_type_same_threshold")):
            assert row.low >= 0.3, row.key
        if row.key.startswith("ce_backfill_threshold_"):
            assert row.low >= 0.2, row.key


# ---- read spy ------------------------------------------------------------------------------------------------------

# Read even with the parent off, because the reader fetches the value before it looks at the switch.
READ_BUT_NOT_USED: dict[str, str] = {
    "procedure_monitor_trigger_count": "read on each recovery, before the monitor asks whether a learner is wired",
    "procedure_max_per_session": "same",
    "comention_v2_enabled": "with linking off it only reports zero counts (the plan is empty)",
    "cooccurrence_v2_enabled": "same",
}


def _live() -> list:
    return [s for s in registry.SETTINGS if s.key in KEYS_3 and s.applies != "restart"]


async def _workload(db, mock_embeddings, off: frozenset[str] = frozenset()) -> set[str]:
    """Build the components main builds for these keys, each only under the switches main builds it under, arm the
    spy, then run the sleep passes, the live linkers and the learners. Return the fields read after start."""
    import asyncio
    import datetime
    import uuid
    from unittest.mock import AsyncMock, MagicMock, patch

    from sqlalchemy import text

    from nous.brain.brain import Brain
    from nous.brain.graph_densifier import GraphDensifier
    from nous.brain.graph_linker import GraphLinker
    from nous.brain.schemas import ReasonInput, RecordInput
    from nous.cognitive.layer import CognitiveLayer
    from nous.cognitive.rubric import RubricManager
    from nous.cognitive.schemas import ToolResult, TurnResult
    from nous.config import register_shared_settings
    from nous.events import Event
    from nous.handlers.decision_graph_linker import DecisionGraphLinker
    from nous.handlers.episode_summarizer import EpisodeSummarizer
    from nous.handlers.fact_graph_linker import FactGraphLinker
    from nous.handlers.job_lessons import JobLessonLearner
    from nous.handlers.procedure_graph_linker import ProcedureGraphLinker
    from nous.handlers.procedure_learner import ProcedureLearner
    from nous.handlers.rubric_evolver import RubricEvolver
    from nous.handlers.session_monitor import SessionTimeoutMonitor
    from nous.handlers.sleep_handler import SleepHandler
    from nous.heart import FactInput, Heart
    from nous.heart.schemas import ProcedureInput
    from nous.storage.models import Episode, OutcomeSignal
    from tests import test_settings_read_spy as spy

    agent = "spy-read-spy-3"
    await spy._sweep(db, agent)
    settings = spy.SpySettings(_env_file=None, agent_id=agent)
    spy._switches_on(settings, off)
    register_shared_settings(settings)
    brain = Brain(database=db, settings=settings, embedding_provider=mock_embeddings)
    heart = Heart(db, settings, embedding_provider=mock_embeddings)
    bus = MagicMock()
    linker = GraphLinker(db=db, embedder=mock_embeddings, settings=settings, agent_id=agent)
    facts = [  # long enough for the reranker's length floor, alike enough to be candidates of each other
        await heart.learn(
            FactInput(
                content=f"Alice Walker deploys the billing service every night at two, after the nightly report, {i}",
                category="technical",
                subject="billing deploy",
                confidence=0.9,
            )
        )
        for i in range(4)
    ]
    spy._change(settings, "auto_link_max", 0)  # left unlinked, so the sleep backfill takes them as orphans
    decisions = [  # reviewed successes with one text: a cluster the procedure learner reads its knobs on
        await brain.record(
            RecordInput(
                description="Deploy the billing service nightly at two in the morning",
                context="The billing service deploys nightly; Alice Walker owns the deploy window.",
                confidence=0.85,
                category="architecture",
                stakes="medium",
                reasons=[ReasonInput(type="analysis", text="deploy window")],
            )
        )
        for _ in range(3)
    ]
    for d in decisions:
        await brain.review(d.id, "success", "deployed")
    decision = decisions[0]
    procedures = [
        await heart.store_procedure(
            ProcedureInput(
                name=f"spy billing deploy {i}",
                domain="ops",
                description="Deploy billing at night",
                core_tools=["read_file"],
            )
        )
        for i in range(2)
    ]
    async with db.session() as s:  # finished conversations with one lesson, and outcome signals for the rubric
        await s.execute(
            text(
                "INSERT INTO nous_system.agents (id, name, config) VALUES (:id, 'spy', '{}') "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {"id": agent},
        )
        episodes = [
            Episode(
                agent_id=agent,
                summary=f"spy deploy {i}",
                outcome="success",
                ended_at=datetime.datetime.now(datetime.UTC),
                lessons_learned=["Check the report window before deploying billing"],
            )
            for i in range(3)
        ]
        s.add_all(episodes)
        await s.flush()
        s.add_all(
            OutcomeSignal(agent_id=agent, episode_id=e.id, signal_type=t)
            for e in episodes
            for t in ("completed", "praised")
        )
        await s.commit()
    built = lambda make: spy._build(make)  # noqa: E731
    learner = None
    if "procedure_learning_enabled" not in off:
        learner = built(lambda: ProcedureLearner(brain, heart, mock_embeddings, settings, llm_client=MagicMock()))
    densifier = None
    if "graph_backfill_enabled" not in off:
        densifier = built(lambda: GraphDensifier(db, linker, mock_embeddings, settings, agent))
    sleep = built(lambda: SleepHandler(brain, heart, settings, bus, llm_client=MagicMock()))
    sleep._graph_densifier = densifier
    sleep._procedure_learner = learner
    if learner is not None and "job_lessons_enabled" not in off:
        sleep._job_lessons = built(lambda: JobLessonLearner(learner=learner, heart=heart, settings=settings))
    if "rubric_enabled" not in off:
        sleep._rubric_evolver = built(
            lambda: RubricEvolver(
                rubric_manager=RubricManager(db=db, agent_id=agent), db=db, settings=settings, agent_id=agent
            )
        )
    if "rubric_enabled" not in off:
        await RubricManager(db=db, agent_id=agent).seed_v1()
    monitor = built(lambda: SessionTimeoutMonitor(bus, settings, heart=heart))
    layer = built(lambda: CognitiveLayer(brain, heart, settings, identity_prompt="You are Nous."))
    layer._monitor._procedure_learner = learner  # main wires it only beside the learner
    context = await layer.pre_turn(agent, "sess-spy-3", "how do I deploy billing")
    context.recalled_procedure_ids = [str(procedures[0].id)]
    layer._monitor._last_errors["sess-spy-3"] = [{"tool": "bash", "error": "permission denied"}]
    linkers = []
    if "cross_type_linking_enabled" not in off:
        linkers = [
            built(lambda: FactGraphLinker(linker, settings, bus)),
            built(lambda: DecisionGraphLinker(brain, linker, mock_embeddings, settings, bus)),
            built(lambda: ProcedureGraphLinker(linker, mock_embeddings, settings, bus)),
        ]
    summarizer = built(lambda: EpisodeSummarizer(heart, brain, settings, bus, MagicMock(), graph_linker=linker))
    summarizer._embedder = mock_embeddings
    stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
    spy.READS = set()
    try:
        with (
            patch("nous.brain.backfill_rerank.CROSS_ENCODER_AVAILABLE", True),
            patch("nous.brain.backfill_rerank.cross_encoder_rerank", spy._fake_rerank),
            patch("nous.handlers.sleep_handler.call_background_llm_structured", AsyncMock(return_value=None)),
        ):
            # the idle check loop reads its interval on each round
            loop = asyncio.create_task(monitor._check_loop())
            await asyncio.sleep(0)
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
            # the live linkers, as the bus hands them a new fact, decision and procedure
            if linkers:
                fact_linker, decision_linker, procedure_linker = linkers
                await fact_linker.handle(
                    Event(
                        type="fact_learned",
                        agent_id=agent,
                        data={"fact_id": str(facts[0].id), "content": facts[0].content},
                    )
                )
                await decision_linker.handle(
                    Event(type="decision_recorded", agent_id=agent, data={"decision_id": str(decision.id)})
                )
                await procedure_linker.handle(
                    Event(
                        type="procedure_stored",
                        agent_id=agent,
                        data={
                            "procedure_id": str(uuid.uuid4()),
                            "description": "Deploy billing at night",
                            "domain": "ops",
                        },
                    )
                )
            await summarizer._link_similar_episodes(uuid.uuid4(), "The billing deploy runs nightly at two")
            # a turn that recovers from a tool error, with a procedure in its context
            await layer.post_turn(
                agent,
                "sess-spy-3",
                TurnResult(response_text="Done.", tool_results=[ToolResult(tool_name="read_file")]),
                context,
            )
            # the sleep passes that hold these keys (the rubric with fewer outcomes and more versions than its defaults)
            spy._change(settings, "rubric_min_episodes_for_correlation", 5)
            spy._change(settings, "rubric_max_versions_per_week", 7)
            for phase in (
                sleep._phase_reflect,
                sleep._phase_resolve_contradictions,
                sleep._phase_stale_scan,
                sleep._phase_cluster_consolidation,
                sleep._phase_prune_dead_edges,
                sleep._phase_graph_densification,
                sleep._phase_generalize,
                sleep._phase_job_lessons,
                sleep._phase_evolve_rubric,
            ):
                await phase(stats)
            if densifier is not None:  # again with the improved linkers and the reranker off: the other thresholds
                for key in ("comention_v2_enabled", "cooccurrence_v2_enabled", "ce_backfill_enabled"):
                    spy._change(settings, key, False)
                await sleep._phase_graph_densification(stats)
        seen = spy.READS
    finally:
        spy.READS = None
        register_shared_settings(None)
        await heart.close()
        await brain.close()
        await spy._sweep(db, agent)
    return seen


@pytest.mark.postgres_only
async def test_every_live_key_is_read_after_start_and_only_with_its_parents_on(db, mock_embeddings):
    from tests import test_settings_read_spy as spy

    checked = _live()
    seen = await _workload(db, mock_embeddings)
    unread = {s.key for s in checked if s.key not in seen}
    assert unread == set(), f"never read after start (copied at start, or a path the run misses): {sorted(unread)}"
    # One run per depth of parent, with every parent of that depth off and the rest on: a child read with its
    # parent off has the wrong parent.
    parents = {p for s in checked for p in s.depends_on}
    still_read: set[str] = set()
    for depth in sorted({spy._depth(p) for p in parents}):
        off = frozenset(p for p in parents if spy._depth(p) == depth)
        reached = await _workload(db, mock_embeddings, off)
        wrong = {s.key for s in checked if s.key in seen and s.key in reached and off & set(s.depends_on)}
        assert not wrong - set(READ_BUT_NOT_USED), f"read although a parent is off ({sorted(off)}): {sorted(wrong)}"
        still_read |= wrong
    assert still_read == set(READ_BUT_NOT_USED), f"listed but not read: {sorted(set(READ_BUT_NOT_USED) - still_read)}"


@pytest.mark.postgres_only
def test_saved_restart_switches_reach_the_components_built_at_start(monkeypatch):
    """Through the real create_components: the backfill and procedure learning switches saved off are applied by the
    first load, before main decides whether to build the densifier and the learner."""
    import asyncio
    import uuid

    from sqlalchemy import text

    import nous.main as main
    from nous.autonomy import tool_guard
    from tests.test_autonomy_boot import _run, _settings, _sql

    agent_id = f"test-settings-3-boot-{uuid.uuid4().hex[:8]}"
    settings = _settings(agent_id)
    assert settings.graph_backfill_enabled and settings.procedure_learning_enabled and settings.sleep_enabled

    async def already_migrated(engine: object) -> None:
        async with engine.begin() as connection:  # type: ignore[attr-defined]
            await connection.execute(
                text("INSERT INTO nous_system.agents (id, name, config) VALUES (:id, 'x', '{}')"), {"id": agent_id}
            )

    monkeypatch.setattr(main, "run_migrations", already_migrated)
    saved = [  # each with its matching record, as the store writes them
        statement
        for key in ("graph_backfill_enabled", "procedure_learning_enabled")
        for statement in (
            (
                "INSERT INTO nous_system.autonomy_settings (agent_id, key, value, updated_by) "
                "VALUES (:a, :k, 'false'::jsonb, 'owner')",
                {"a": agent_id, "k": key},
            ),
            (
                "INSERT INTO nous_system.autonomy_settings_log (agent_id, key, old_value, new_value, actor) "
                "VALUES (:a, :k, NULL, 'false'::jsonb, 'owner')",
                {"a": agent_id, "k": key},
            ),
        )
    ]

    async def scenario() -> None:
        await _sql(settings, *saved)
        components: dict | None = None
        try:
            components = await main.create_components(settings)
            await asyncio.sleep(0)
            sleep_handler = components["sleep_handler"]
            # mutant: the first load skips restart rows, or main builds them before the load
            assert (settings.graph_backfill_enabled, settings.procedure_learning_enabled) == (False, False)
            assert sleep_handler._graph_densifier is None and sleep_handler._procedure_learner is None
        finally:
            if components is not None:
                await main.shutdown_components(components)
            await _sql(
                settings,
                ("DELETE FROM nous_system.autonomy_settings WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.autonomy_settings_log WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM heart.rubric_versions WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.agents WHERE id = :a", {"a": agent_id}),
            )
            tool_guard.install(None)

    _run(scenario)
