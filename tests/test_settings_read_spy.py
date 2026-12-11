"""Read spy: every setting added in Settings to UI 2a is read AFTER start, on the real code path.

The scan (tests/settings_reads.py) is a tripwire and the per-key reader tests cover the corrected parents, but a key
copied once in an ``__init__`` would still pass both if the AST scan misses the form. This test builds the real
components with a Settings that records every field read, arms the recorder once they are built, runs a context
build, a recall pipeline and a sleep pass with every parent switch on, and asserts each added key was read later.
"""

from __future__ import annotations

import datetime
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from nous.autonomy import registry
from nous.autonomy.store import AutonomyStore
from nous.config import Settings, register_shared_settings
from nous.handlers.sleep_handler import SleepHandler
from tests.test_settings_2a import _STATS, ADDED, _set, _sleep

_FIELDS = frozenset(Settings.model_fields)
READS: set[str] | None = None  # None = not armed (start-up reads are not counted)


# Keys the run below cannot reach, each with why. A key listed here is checked only by the AST scan and, where one is
# named, by the test of the code that reads it. A key the run does reach must come off this list (the test says so).
_NEEDS = "needs a profile card or entity profile that is already written and shown"
UNREACHED: dict[str, str] = {
    "entity_profile_max_lines": "when a profile is settled, needs a model reply (test_entity_profile_settings)",
    "entity_profile_max_tokens": "same (test_entity_profile_settings)",
    "exemplar_density_threshold": "FactExtractor.extract_and_store, needs a model reply (test_exemplar_mode)",
    "exemplar_extraction_enabled": "same (test_exemplar_mode)",
    "exemplar_leg_score": "read when an exemplar hit is turned into a result, which needs a vector above the floor",
    "followup_first_turn_episode": "needs a stored earlier episode shown on a first turn (test_followup_association)",
    "graph_recall_decay": "when a neighbour of a decision hit is scored, needs a scored decision",
    "keyed_fact_leg_r2_max_candidates": "keyed-fact leg round 2, needs entity keys (test_keyed_fact_leg)",
    "keyed_fact_leg_r2_max_keys": "same (test_keyed_fact_leg)",
    "proc_catalog_desc_chars": "needs a catalogued procedure in the prompt (test_f079_pull_delivery)",
    "proc_catalog_max_chars": "same (test_f079_pull_delivery)",
    "proc_passive_injection_enabled": "needs a procedure the plan asks for (test_f079_pull_delivery)",
    "profile_card_episodes": "when the card writer builds its source, needs a model reply (test_profile_card_settings)",
    "profile_card_max_entries": "same (test_profile_card_settings)",
    "profile_card_max_tokens": "same (test_profile_card_settings)",
    "profile_identity_dedup_scope": _NEEDS + " (test_tiered_context)",
    "profile_intent_leg_min_score": _NEEDS + ": no test of its own, only the AST scan",
    "recall_max_parent_episodes": "read by the recall_deep tool only: no test of its own, only the AST scan",
    "recall_parent_episode_truncate": "recall_deep tool and parent-episode block: no test of its own, AST scan only",
    "spreading_score_depth1_parity": "when a spread hop is scored, needs a seed with a first hop",
}


class SpySettings(Settings):
    """A Settings that logs each field read while ``READS`` is a set."""

    def __getattribute__(self, name: str):
        if READS is not None and name in _FIELDS:
            READS.add(name)
        return super().__getattribute__(name)


# Switches that hide what they sit beside when on: with mmr_skip_after_ce on, MMR is skipped whenever the cross encoder
# reorders, so the run never reaches mmr_diversity_weight.
_ON_HIDES = {"mmr_skip_after_ce"}


def _change(settings: Settings, key: str, value) -> None:
    """Set a value as the screen does, while not counting the reads the store's own re-validation makes."""
    global READS
    armed, READS = READS, None
    try:
        _set(settings, key, value)
    finally:
        READS = armed


def _switches_on(settings: Settings, off: frozenset[str] = frozenset()) -> None:
    """Turn on every switch a registered row depends on, as the screen would, then turn off those in ``off``."""
    store = AutonomyStore(None, settings)
    keys = {p for s in registry.SETTINGS for p in s.depends_on}
    keys |= {
        s.key
        for s in registry.SETTINGS
        if Settings.model_fields[s.key].annotation is bool and not s.key.endswith("_only") and s.key not in _ON_HIDES
    }
    for key in _ON_HIDES:
        store._set(key, False)
    for key in keys:
        is_text = Settings.model_fields[key].annotation is str
        store._set(key, ("false" if is_text else False) if key in off else ("true" if is_text else True))


async def _sweep(db, agent_id: str) -> None:
    """Delete what the test committed under its own agent id, table by table until no foreign key is left in the way."""
    async with db.session() as s:
        rows = await s.execute(
            text(
                "SELECT table_schema, table_name FROM information_schema.columns WHERE column_name = 'agent_id' "
                "AND table_schema IN ('brain', 'heart', 'nous_system')"
            )
        )
        tables = [tuple(r) for r in rows]
    for _ in range(6):
        left = []
        for schema, table in tables:
            try:
                async with db.session() as s:
                    await s.execute(text(f'DELETE FROM "{schema}"."{table}" WHERE agent_id = :a'), {"a": agent_id})
                    await s.commit()
            except Exception:
                left.append((schema, table))
        tables = left
        if not tables:
            return
    raise AssertionError(f"could not clean {tables}")


async def _fake_rerank(query, candidates, text_fn, *, model_name, max_candidates, text_limit):
    """Stands in for the cross encoder, which CI does not load: reorders the head so the callers go on to read the
    keys that follow a reorder."""
    return list(reversed(candidates))


async def _workload(db, mock_embeddings, off: frozenset[str] = frozenset()) -> set[str]:
    """Run the workload on a fresh spy with every switch on except those in ``off``; return the fields read after
    start."""
    global READS
    from nous.api.retrieval_pipeline import run_recall_pipeline
    from nous.brain.brain import Brain
    from nous.brain.graph_densifier import GraphDensifier
    from nous.brain.schemas import ReasonInput, RecordInput
    from nous.cognitive.layer import CognitiveLayer
    from nous.cognitive.schemas import FrameSelection
    from nous.handlers.exemplar_ingest import ingest_exemplars
    from nous.heart import FactInput, Heart
    from nous.heart.date_window import DateWindowParser
    from nous.heart.entity_profile import EntityProfileWriter
    from nous.heart.profile_card import ProfileCardWriter
    from nous.heart.query_expansion import QueryExpander
    from nous.heart.residual_activation import ResidualActivator
    from nous.observability.retrieval_trace import RetrievalTrace
    from nous.storage.models import Episode

    agent = "spy-read-spy"  # fixed: the mock vectors hash the text, so the run is the same every time
    await _sweep(db, agent)
    settings = SpySettings(_env_file=None, agent_id=agent)
    _switches_on(settings, off)
    # Two switches no row of ours depends on, which the cross-episode pass needs besides its own.
    AutonomyStore(None, settings)._set("chunk_consolidation_enabled", True)
    register_shared_settings(settings)
    brain = Brain(database=db, settings=settings, embedding_provider=mock_embeddings)
    heart = Heart(db, settings, embedding_provider=mock_embeddings)
    layer = CognitiveLayer(brain, heart, settings, identity_prompt="You are Nous.")
    activator = ResidualActivator(settings=settings, wm=heart.working_memory, db=db)
    # main builds each of these only under its own switch, so a run with that switch off does not build it
    if "residual_activation_enabled" not in off:
        heart.set_residual_activator(activator)
    if "query_expansion_enabled" not in off:
        heart.set_query_expander(QueryExpander(llm=object(), settings=settings, db=None))
    heart.date_window_parser = DateWindowParser(object(), settings)
    facts = [
        await heart.learn(
            FactInput(
                content=f"spy fact {i}: the deploy runs nightly", category="technical", subject="deploy", confidence=0.9
            )
        )
        for i in range(5)
    ]
    others = [
        await heart.learn(
            FactInput(
                content=f"zebra {i} grazes on the savanna grass every morning",
                category="technical",
                subject="zoo",
                confidence=0.9,
            )
        )
        for i in range(3)
    ]
    decision = await brain.record(
        RecordInput(
            description="Run the deploy nightly",
            confidence=0.85,
            category="architecture",
            stakes="medium",
            reasons=[ReasonInput(type="analysis", text="deploy window")],
        )
    )
    async with db.session() as s:  # the date leg reads in-window facts, by event date or (with intervals) by valid_from
        await s.execute(
            text("UPDATE heart.facts SET event_date = :d, valid_from = :d WHERE agent_id = :ag"),
            {"d": datetime.date.today(), "ag": agent},
        )
        await s.commit()
    async with db.session() as s:  # links out of the hits, so spreading and the link expansion have something to reach
        for i, f in enumerate(facts):
            for tgt, kind in ((others[i % 3].id, "fact"), (decision.id, "decision")):
                await s.execute(
                    text(
                        "INSERT INTO brain.graph_edges (source_id, target_id, source_type, target_type, agent_id, "
                        "relation) "
                        "VALUES (:a, :b, 'fact', :k, :ag, 'related_to') ON CONFLICT DO NOTHING"
                    ),
                    {"a": f.id, "b": tgt, "k": kind, "ag": agent},
                )
        await s.commit()
    today = datetime.date.today()
    async with db.session() as s:  # an exemplar stream, for the ingest and the classification-shaped recall leg
        ep = Episode(agent_id=agent, summary="spy exemplar episode")
        s.add(ep)
        await s.commit()
        episode_id = ep.id
    stream = "".join(f"how do I reset my card pin {agent} {i}\nlabel: {i}\n" for i in range(3))
    question = "what changed with the nightly deploy runs during the last week"
    frame = FrameSelection(
        frame_id="task",
        frame_name="Task",
        confidence=0.9,
        match_method="pattern",
        default_category="tooling",
        default_stakes="medium",
    )
    expand = AsyncMock(return_value={"alternative_queries": ["when is the deploy", "nightly job schedule"]})
    window = AsyncMock(return_value={"has_date": True, "start_date": today.isoformat(), "end_date": today.isoformat()})
    READS = set()
    try:
        with (
            patch("nous.heart.query_expansion.call_with_tool_choice", expand),
            patch("nous.handlers.call_background_llm_structured", window),
            # no model on the machine: a fake scorer that reverses the list, so the reranker path always runs
            patch("nous.heart.heart.CROSS_ENCODER_AVAILABLE", True),
            patch("nous.heart.heart.cross_encoder_rerank", _fake_rerank),
        ):
            await layer.pre_turn(
                agent,
                "sess-spy",
                question,
                channel="telegram:1",
                last_assistant_text="The deploy runs nightly.",
                last_assistant_age_s=30.0,
            )
            await layer.pre_turn(agent, "sess-spy", "and last week?")
            await layer.pre_turn(agent, "sess-spy3", "hi, can you tell me about the deploy")
            await layer._context.build(
                agent, "sess-spy2", question, frame, entity_profiles=True, is_first_turn=True, turn_number=1
            )
            await run_recall_pipeline(
                query=question,
                heart=heart,
                brain=brain,
                settings=settings,
                limit=5,
                trace=RetrievalTrace(capture_candidates=False),
            )
            if "residual_activation_enabled" not in off:
                surfaced = [(f.id, "fact", 0.9 - i / 10, f.content) for i, f in enumerate(facts)]
                await activator.record_surfaced(agent, "sess-spy", 1, surfaced)
                acts = await activator.compute_activations(agent, "sess-spy", 2) or {f.id: 0.5 for f in facts}
                activator.seed_for_spreading(acts)
                activator.boost_scores([SimpleNamespace(id=f.id, score=0.4) for f in facts], acts)
                _change(settings, "residual_decay_mode", "power_law")  # changed while running, as the screen does
                await activator.compute_activations(agent, "sess-spy", 3)
            if "spreading_activation_enabled" not in off:
                _change(settings, "spreading_activation_enabled", "auto")  # the density gate reads its threshold
            await run_recall_pipeline(
                query=question,
                heart=heart,
                brain=brain,
                settings=settings,
                limit=5,
            )
            # the sleep pass: the blocks that hold these keys
            me = _sleep(settings)
            me._heart = heart
            with (
                patch("nous.brain.tinyhippo_lite.run_stc_consolidation", AsyncMock(return_value=dict(_STATS))),
                patch("nous.brain.tinyhippo_lite.homeostatic_downscale", AsyncMock(return_value=0)),
            ):
                await SleepHandler._phase_stc_consolidation(me, {})
            await SleepHandler._phase_prune_hub_snapshots(me, {})
            # the sleep writers, with a model that answers nothing usable: what they read before and around the call
            if "entity_profile_writer_enabled" not in off:
                await EntityProfileWriter(db, settings, MagicMock(), agent).run_sleep()
                await EntityProfileWriter(db, settings, MagicMock(), agent).rebuild("deploy")
            if "profile_card_writer_enabled" not in off:
                await ProfileCardWriter(db, settings, MagicMock(), agent).run_sleep()
            if "exemplar_extraction_enabled" not in off:
                await ingest_exemplars(heart, settings, stream, episode_id, agent, logging.getLogger("spy"))
            await run_recall_pipeline(
                query="did I get charged twice", heart=heart, brain=brain, settings=settings, limit=5
            )
            dens = GraphDensifier(db, MagicMock(), None, settings, agent)
            await dens.backfill_chunks_cross_episode_live()
        seen = READS
    finally:
        READS = None
        register_shared_settings(None)
        await heart.close()
        await brain.close()
        await _sweep(db, agent)
    return seen


# Read even with the parent off, because the reader fetches the value before it looks at the switch; no effect.
READ_BUT_NOT_USED: dict[str, str] = {
    "keyed_fact_leg_k": "read as a default by helpers that get no rows when the leg is off",
    "keyed_fact_leg_k2": "same",
    "keyed_fact_leg_score": "same",
    "mmr_skip_after_ce": "heart.recall reads it while it works out whether MMR is blocked, before it reads mmr_enabled",
    "spreading_budget_enabled": "asked on every recall, then it cuts only rows found by links, and there are none",
    "spreading_query_gate_order_only": "read to pick between two empty maps when the gate is off",
    "query_expansion_original_weighted": "heart.recall reads it before it asks whether there are extra wordings",
}


def _depth(key: str) -> int:
    """How many switches deep a switch is: 0 when no row makes it depend on anything."""
    row = next((r for r in registry.SETTINGS if r.key == key), None)
    return 0 if row is None or not row.depends_on else 1 + max(_depth(p) for p in row.depends_on)


@pytest.mark.postgres_only
async def test_every_added_key_is_read_after_start_and_only_with_its_parents_on(db, mock_embeddings):
    seen = await _workload(db, mock_embeddings)
    unread = {s.key for s in ADDED if s.key not in seen}
    assert unread == set(UNREACHED), (
        f"read after start but still listed: {sorted(set(UNREACHED) - unread)}; "
        "never read after start (copied at start, or a path the run does not reach): "
        f"{sorted(unread - set(UNREACHED))}"
    )
    # A parent is a switch the child does nothing without. One run per depth of parent, with every parent of that
    # depth off and the rest on, so a child's other switches are on and cannot be what hides it. A child read with
    # its parent off has the wrong parent.
    parents = {p for s in ADDED for p in s.depends_on}
    still_read: set[str] = set()
    for depth in sorted({_depth(p) for p in parents}):
        off = frozenset(p for p in parents if _depth(p) == depth)
        reached = await _workload(db, mock_embeddings, off)
        wrong = {s.key for s in ADDED if s.key in seen and s.key in reached and off & set(s.depends_on)}
        assert not wrong - set(READ_BUT_NOT_USED), f"read although a parent is off ({sorted(off)}): {sorted(wrong)}"
        still_read |= wrong
    assert still_read == set(READ_BUT_NOT_USED), f"listed but not read: {sorted(set(READ_BUT_NOT_USED) - still_read)}"
