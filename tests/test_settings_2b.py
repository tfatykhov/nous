"""Settings to UI, Phase 2 batch "What Nous stores": the card and group shape of its rows, each key's parent checked
against the code that reads it, the ranges a chunker accepts, and a real reader for the keys whose reader is cheap to
call. Every key is also saved and reset through the real store by the parametrised tests of ``test_settings_store.py``
(they run over ``registry.SETTINGS``), and the live ones are read after start by ``test_settings_read_spy.py``. Only
field names and plain values are asserted. Each test names the mutant it kills."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from nous.autonomy import registry
from nous.autonomy.store import AutonomyStore
from nous.config import Settings
from nous.handlers import cap_candidate_facts
from nous.heart.chunking import chunk_text, chunk_transcript
from nous.heart.document_chunker import chunk_document
from nous.heart.result_memory import classify_for_memory
from tests import settings_reads
from tests.settings_reads import scan

# The keys this batch registers (2a registered four rows of the card before it: they are left to its tests). One of
# them, contradiction_detection, sits in the recall card under the switch its reader checks.
RESTART_2B = frozenset(
    {
        "decision_sweep_interval",
        "correction_extraction_enabled",
        "admission_control_enabled",
        "admission_shadow_mode",
        "admission_threshold",
        "admission_w_utility",
        "admission_w_confidence",
        "admission_w_novelty",
        "admission_w_recency",
        "admission_w_type_prior",
    }
)
KEYS_2B = RESTART_2B | frozenset(
    {
        "auto_link_threshold",
        "auto_link_max",
        "decision_relink_on_update_enabled",
        "decision_session_id_enabled",
        "outside_judge_lineage_grades_enabled",
        "working_memory_ttl_hours",
        "working_memory_sweep_interval_seconds",
        "working_memory_sweep_batch_size",
        "supersession_lineage_mode",
        "override_prior_marking_enabled",
        "supersession_key_resolution_enabled",
        "supersession_policy",
        "supersession_key_candidates_cap",
        "fact_replacement_mode",
        "supersession_classifier_max_per_hour",
        "supersession_sweep_max_pairs",
        "same_slot_conflict_routing_enabled",
        "fact_supersession_threshold",
        "contradiction_detection",
        "contradiction_recheck_cooldown_days",
        "extraction_enumerative_enabled",
        "enumerative_density_threshold",
        "enumerative_max_facts_per_episode",
        "enumerative_max_chunks_per_episode",
        "enumerative_extraction_max_per_hour",
        "enumerative_classifier",
        "enumerative_min_content_chars",
        "entity_keys_max_per_fact",
        "entity_key_min_chars",
        "correction_input_max_chars",
        "correction_max_tokens",
        "correction_min_principle_chars",
        "knowledge_extractor_max_chars",
        "fact_min_content_chars",
        "fact_dedup_threshold",
        "fact_native_cosine_threshold",
        "fact_dedup_tiebreaker_enabled",
        "fact_band_classification_max_per_hour",
        "candidate_facts_event_limit",
        "extraction_coverage_broadened",
        "extraction_input_hardening_enabled",
        "episode_relink_enabled",
        "episode_relink_min_age_hours",
        "episode_relink_max_per_cycle",
        "abandoned_recovery_enabled",
        "abandoned_recovery_min_age_hours",
        "abandoned_recovery_max_per_cycle",
        "abandoned_recovery_min_transcript_chars",
        "abandoned_recovery_summary_fallback_enabled",
        "abandoned_recovery_min_summary_chars",
        "abandoned_recovery_mark_abandoned_enabled",
        "abandoned_recovery_mark_age_days",
        "abandoned_recovery_mark_max_per_cycle",
        "transcript_message_max_chars",
        "episode_lessons_max_chars",
        "episode_chunk_max_per_episode",
        "episode_seed_summary_chars",
        "episode_min_content_length",
        "episode_summary_max_tokens",
        "episode_chunk_size",
        "episode_chunk_overlap",
        "episode_chunk_turn_aware",
        "episode_chunk_min_transcript_chars",
        "episode_open_threads",
        "document_ingest_enabled",
        "document_chunk_size",
        "document_chunk_overlap",
        "document_chunk_min_chars",
        "attachments_max_per_message",
        "attachments_persist",
        "attachments_ingest_text_files",
        "attachments_ingest_pdfs",
        "attachments_pdf_max_transcription_tokens",
        "result_memory_scheduled",
        "result_memory_min_chars",
        "result_memory_summary_chars",
        "result_memory_max_chars",
        "result_memory_sweep_lookback_hours",
        "result_memory_max_attempts",
    }
)
STORES_GROUPS = (
    "Facts: what is kept",
    "Facts: when a new one replaces an old one",
    "Episodes and their chunks",
    "Documents and attachments",
    "Working memory and decisions",
)
# Read before the store loads (main.py warns on them first), or a free-text model name: they stay server settings.
DEFERRED = (
    "result_memory_enabled",
    "episode_chunks_enabled",
    "attachments_enabled",
    "attachments_default_prompt",
    "attachments_pdf_transcription_model",
    "temporal_intervals_enabled",
    "temporal_supersession_enabled",
)

by = registry.setting_by_key


@pytest.fixture(scope="module")
def found() -> settings_reads.Scan:
    return scan()


def _set(settings: Settings, key: str, value) -> None:
    AutonomyStore(None, settings)._set(key, value)


def _funcs(found: settings_reads.Scan, key: str) -> set[tuple[str, str]]:
    return {(r.file, r.func) for r in found.reads if r.field == key}


# ---- shape ---------------------------------------------------------------------------------------------------------


def test_the_card_holds_this_batchs_keys_in_its_five_groups_and_ten_wait_for_a_restart():
    # mutant: a key left out, put in another card, or marked to apply at once although its reader copies it at start
    assert len(KEYS_2B) == 89 and len(RESTART_2B) == 10
    for key in KEYS_2B:
        row = by(key)
        assert row is not None, key
        assert (row.applies == "restart") is (key in RESTART_2B), key
        if key == "contradiction_detection":
            assert (row.card, row.group) == (registry.RECALL, "Graph recall")
        else:
            assert row.card == registry.STORES, key
    groups = [r.group for r in registry.SETTINGS if r.card == registry.STORES]
    assert tuple(dict.fromkeys(groups)) == STORES_GROUPS
    assert not [r.key for r in registry.SETTINGS if r.card == registry.STORES and r.applies == "restart" and r.key not in RESTART_2B]
    for key in DEFERRED:
        assert by(key) is None, key


def test_the_help_of_every_row_is_one_short_plain_sentence():
    # mutant: a developer note (feature number, spec, calibration) shown as help
    for key in KEYS_2B:
        text = Settings.model_fields[key].description or ""
        assert 20 <= len(text) <= 200, (key, len(text))
        assert not re.search(
            r"\bF\d{2,3}\b|\bPR \d|Phase|codex|NOUS_|\bspec\b|\bCALIBRATION\b|\d{4}-\d\d-\d\d", text
        ), key


# ---- parents and ranges against the code that reads them ----------------------------------------------------------


def test_every_live_key_is_read_where_it_is_used_and_every_restart_key_at_start(found):
    # mutant: a dead control (no reader at use), or a restart row nothing reads at start
    for key in KEYS_2B - RESTART_2B:
        assert [r for r in found.reads if r.field == key and not r.start], key
    for key in ("decision_sweep_interval", "correction_extraction_enabled", "admission_control_enabled"):
        assert [r for r in found.reads if r.field == key and r.start], key


def test_the_parents_hold_against_their_readers(found):
    # mutant: each is a parent that was wrong against the reader (see the comment on each)
    # the contradiction pass runs only inside graph recall, and a row's parent must be in its own card
    assert by("contradiction_detection").depends_on == ("graph_recall_enabled",)
    # the enumerative extractor cuts with the episode chunk sizes, so they do not wait for the chunk switch
    for key in ("episode_chunk_size", "episode_chunk_overlap", "episode_chunk_min_transcript_chars"):
        assert by(key).depends_on == ()
        assert any(file == "nous/handlers/enumerative_extractor.py" for file, _ in _funcs(found, key)), key
    # the hourly budget is also spent by the subject supersession of heart.learn, with or without key resolution
    assert by("supersession_classifier_max_per_hour").depends_on == ()
    # the retire age is read inside the recovery pass, under its own switch
    assert by("abandoned_recovery_mark_age_days").depends_on == ("abandoned_recovery_mark_abandoned_enabled",)
    assert _funcs(found, "abandoned_recovery_mark_age_days") == {
        ("nous/handlers/sleep_handler.py", "SleepHandler._phase_recover_abandoned_episodes")
    }
    # the knowledge extractor runs on the compaction event only
    assert by("knowledge_extractor_max_chars").depends_on == ("compaction_enabled",)
    # the restart switches parent their live knobs: the screen shows the saved switch until the restart
    for key in ("correction_input_max_chars", "correction_max_tokens", "correction_min_principle_chars"):
        assert by(key).depends_on == ("correction_extraction_enabled",)
    assert by("admission_threshold").depends_on == ("admission_control_enabled",)
    # the attachment ingest goes through ingest_document_text, which stores nothing with document ingest off
    for key in ("attachments_ingest_text_files", "attachments_ingest_pdfs"):
        assert by(key).depends_on == ("attachments_enabled", "document_ingest_enabled")
    # the undated-fact cap is used only with the broadened extraction; without it the cap is a fixed 5
    assert by("candidate_facts_stable_limit").depends_on == ("extraction_coverage_broadened",)


def test_the_undated_fact_cap_counts_only_with_the_broadened_extraction():
    # mutant: candidate_facts_stable_limit shown as live with the switch off, where the reader uses a fixed 5
    settings = Settings(_env_file=None, extraction_coverage_broadened=False, candidate_facts_stable_limit=2)
    facts = [{"content": f"fact {i}"} for i in range(8)]
    assert len(cap_candidate_facts(facts, settings)) == 5
    _set(settings, "extraction_coverage_broadened", True)
    assert len(cap_candidate_facts(facts, settings)) == 2


def test_the_chunk_ranges_never_cross():
    # mutant: a range that lets the overlap reach the size, which the chunkers refuse with ValueError
    text = "word " * 4000
    size, overlap, least = (
        by("episode_chunk_size"),
        by("episode_chunk_overlap"),
        by("episode_chunk_min_transcript_chars"),
    )
    assert overlap.high < size.low
    assert chunk_text(text, chunk_size=size.low, overlap=overlap.high, min_chars=least.low)
    turns = "".join(f"User: question {i}\nAssistant: answer {i}\n" for i in range(200))
    assert chunk_transcript(turns, chunk_size=size.low, overlap=overlap.high, min_chars=least.low)
    doc_size, doc_overlap = by("document_chunk_size"), by("document_chunk_overlap")
    assert doc_overlap.high < doc_size.low
    assert chunk_document(
        text, target_size=doc_size.low, overlap=doc_overlap.high, min_chars=by("document_chunk_min_chars").low
    )


# ---- real readers --------------------------------------------------------------------------------------------------


def _subtask(**kw) -> SimpleNamespace:
    base = {
        "task": "check the weather report",
        "result": "The weather in the city is mild with light rain expected tomorrow afternoon. " * 3,
        "status": "completed",
        "error": None,
        "metadata_": {},
        "dag_node_id": None,
        "worker_id": "w1",
        "parent_channel": None,
        "parent_session_id": None,
        "notify": True,
        "final_outcome": None,
    }
    return SimpleNamespace(**{**base, **kw})


def test_the_result_memory_rules_read_their_values_at_each_call():
    # mutant: result_memory_min_chars or result_memory_scheduled copied before the call
    settings = Settings(_env_file=None, result_memory_min_chars=10, result_memory_scheduled=True)
    scheduled = _subtask()
    assert classify_for_memory(scheduled, settings).write is True
    _set(settings, "result_memory_scheduled", False)
    assert classify_for_memory(scheduled, settings).reason == "scheduled_off"
    _set(settings, "result_memory_scheduled", True)
    _set(settings, "result_memory_min_chars", 100000)
    assert classify_for_memory(scheduled, settings).reason == "too_short"


def test_every_row_has_an_env_doc_row_that_points_at_the_screen():
    # mutant: a key on the screen whose env doc row does not say so, or a restart row that does not say it waits
    doc = (Path(__file__).resolve().parents[1] / "docs/reference/environment-variables.md").read_text(encoding="utf-8")
    lines = doc.splitlines()
    for key in KEYS_2B:
        alias = Settings.model_fields[key].validation_alias
        env = alias if isinstance(alias, str) else f"NOUS_{key.upper()}"
        (line,) = [x for x in lines if x.startswith(f"| `{env}` |")]
        row = by(key)
        assert f"Also on the dashboard (Settings > {row.card} > {row.group})" in line, key
        assert ("applies after a restart" in line) is (key in RESTART_2B), key
