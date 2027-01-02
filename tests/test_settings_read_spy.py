"""Read spy: every setting added in Settings to UI 2a, and every live one of 2b, is read AFTER start, on the real code
path.

The scan (tests/settings_reads.py) is a tripwire and the per-key reader tests cover the corrected parents, but a key
copied once in an ``__init__`` would still pass both if the AST scan misses the form. This test builds the real
components with a Settings that records every field read, arms the recorder once they are built, runs a context
build, a recall pipeline, a sleep pass and the writers of what Nous stores (facts, episodes, documents, files and task
results) with every parent switch on, and asserts each added key was read later. A restart setting is left out: it is
applied only at the next start.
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
from nous.brain.schemas import ReasonInput, RecordInput
from nous.config import Settings, register_shared_settings
from nous.handlers.sleep_handler import SleepHandler
from tests.test_settings_2a import _STATS, ADDED, _set, _sleep
from tests.test_settings_2b import KEYS_2B

CHECKED = [s for s in [*ADDED, *(s for s in registry.SETTINGS if s.key in KEYS_2B)] if s.applies != "restart"]

_FIELDS = frozenset(Settings.model_fields)
READS: set[str] | None = None  # None = not armed (start-up reads are not counted)


# Keys the run below cannot reach, each with why. A key listed here is checked only by the AST scan and, where one is
# named, by the test of the code that reads it. A key the run does reach must come off this list (the test says so).
_NEEDS = "needs a profile card or entity profile that is already written and shown"
UNREACHED: dict[str, str] = {
    "entity_profile_max_lines": "when a profile is settled, needs a model reply (test_entity_profile_settings)",
    "entity_profile_max_tokens": "same (test_entity_profile_settings)",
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
    "recall_deep_min_chunks": "read only when the deep-recall cap cuts, and the run leaves the cap off "
    "(test_recall_deep_precision)",
    "recall_deep_min_decisions": "same (test_recall_deep_precision)",
    "recall_deep_min_episodes": "same (test_recall_deep_precision)",
    "recall_deep_min_facts": "same (test_recall_deep_precision)",
    # 2b
    "attachments_max_per_message": "read by the chat routes and the runner when a message carries files "
    "(test_rest_attachments)",
    "fact_band_classification_max_per_hour": "needs a near-duplicate pair inside the similarity band, which the hashed "
    "test vectors never make (test_fact_writes_fail_closed)",
    "outside_judge_lineage_grades_enabled": "read by the outside judge's hourly sweep, which the run never starts "
    "(test_outside_judge_sweep)",
    # recall quality A
    "recall_deep_decision_grouping_threshold": "read when a recall shows two or more decisions with grouping on "
    "(test_recall_decision_grouping)",
    # recall quality C
    "recall_deep_chunk_repeat_threshold": "read when a recall shows two or more dialogue chunks with the dedup on "
    "(test_recall_deep_corrections)",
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


def _build(make):
    """Build a component as main does at start: what its constructor reads is not counted."""
    global READS
    armed, READS = READS, None
    try:
        return make()
    finally:
        READS = armed


def _switches_on(settings: Settings, off: frozenset[str] = frozenset()) -> None:
    """Turn on every switch a registered row depends on, as the screen would, then turn off those in ``off``. A
    restart row is left at the server's value unless a live row depends on it."""
    store = AutonomyStore(None, settings)
    rows = [s for s in registry.SETTINGS if s.applies != "restart"]
    keys = {p for s in rows for p in s.depends_on}
    keys |= {
        s.key
        for s in rows
        if Settings.model_fields[s.key].annotation is bool and not s.key.endswith("_only") and s.key not in _ON_HIDES
    }
    for key in _ON_HIDES:
        store._set(key, False)
    for key in keys:
        if key in {"dreaming_mode", "wide_choice_mode", "later_news_mode"}:
            store._set(key, "off" if key in off else "shadow")
            continue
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
    from nous.heart.dreaming import Dreaming
    from nous.heart.entity_profile import EntityProfileWriter
    from nous.heart.night_question import ask_during_sleep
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
    AutonomyStore(None, settings)._set("dream_max_calls_per_day", 0)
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
                await _build(lambda: EntityProfileWriter(db, settings, MagicMock(), agent)).run_sleep()
                await _build(lambda: EntityProfileWriter(db, settings, MagicMock(), agent)).rebuild("deploy")
            if "profile_card_writer_enabled" not in off:
                await _build(lambda: ProfileCardWriter(db, settings, MagicMock(), agent)).run_sleep()
            if "exemplar_extraction_enabled" not in off:
                await ingest_exemplars(heart, settings, stream, episode_id, agent, logging.getLogger("spy"))
            await run_recall_pipeline(
                query="did I get charged twice", heart=heart, brain=brain, settings=settings, limit=5
            )
            dens = _build(lambda: GraphDensifier(db, MagicMock(), None, settings, agent))
            await dens.backfill_chunks_cross_episode_live()
            await _stores(db, heart, brain, layer, settings, agent, off, decision)
        dreaming = Dreaming(db, settings, mock_embeddings, MagicMock())
        await dreaming.sleep()
        await dreaming.day(
            message=question, query=None, visible=(), render=None, session_id="sess-spy",
            turn_number=2, entry_id=None, comparison=True,
        )
        await dreaming.day(
            message=question, query=None, visible=(), render=None, session_id="sess-spy",
            turn_number=2, entry_id=None, watch_wide=True,
        )
        await ask_during_sleep(dreaming)
        await dreaming.close()
        seen = READS
    finally:
        READS = None
        register_shared_settings(None)
        await heart.close()
        await brain.close()
        await _sweep(db, agent)
    return seen


_NARRATIVE = (
    "User: I spent the morning on the deploy and it went fine after a slow start.\n"
    "Assistant: Good to hear. What slowed it down at first?\n"
    "User: The database migration waited on a lock for a while, then it went through.\n"
    "Assistant: That lock is the nightly report. Moving the deploy an hour later avoids it.\n"
) * 4
_LIST = "User: here is the stock list for the store\n" + "".join(
    f"- shelf {i}: {n} boxes of item number {i}\n" for i, n in enumerate(range(3, 40, 3))
)


async def _stores(db, heart, brain, layer, settings, agent: str, off: frozenset[str], decision) -> None:
    """The writers of what Nous stores, each built only where main builds it (its gate is named beside it), with a model
    that answers with a fixed reply."""
    import base64
    import json
    import tempfile
    import uuid

    from nous.api.attachment_store import maybe_ingest_pdf, maybe_ingest_text_file, persist_attachment
    from nous.api.models import Attachment
    from nous.api.tools import ingest_document_text
    from nous.events import Event
    from nous.handlers.episode_summarizer import EpisodeSummarizer
    from nous.handlers.fact_extractor import FactExtractor
    from nous.handlers.knowledge_extractor import KnowledgeExtractor
    from nous.handlers.session_monitor import SessionTimeoutMonitor
    from nous.heart import FactInput
    from nous.heart.result_memory import ResultMemoryPass, ResultMemoryWriter
    from nous.storage.models import Episode

    async def episode(summary: str) -> uuid.UUID:
        async with db.session() as s:
            ep = Episode(agent_id=agent, summary=summary)
            s.add(ep)
            await s.commit()
            return ep.id

    summary_reply = json.dumps({"summary": "The deploy went fine after a lock wait.", "candidate_facts": []})
    facts_reply = json.dumps(
        {
            "facts": [
                {
                    "content": f"Shelf {i} holds {n} boxes of item number {i}",
                    "subject": f"shelf {i}",
                    "subject_key": f"shelf {i}",
                    "attribute_key": "boxes",
                    "entities": [f"shelf {i}", f"item number {i}"],
                }
                for i, n in enumerate(range(3, 40, 3))
            ]
        }
    )
    known_reply = json.dumps([{"content": "The nightly report holds a database lock", "category": "technical"}])
    lesson_reply = json.dumps(
        {"principle": "Check the report schedule before a deploy", "subject": "deploy", "confidence": 0.9}
    )
    with (
        patch(
            "nous.heart.facts.FactManager._classify_fact_pair",
            AsyncMock(return_value={"relation": "UPDATE", "confidence": 0.95}),
        ),
        patch("nous.handlers.episode_summarizer.call_background_llm", AsyncMock(return_value=summary_reply)),
        patch(
            "nous.handlers.enumerative_extractor.call_background_llm_structured",
            AsyncMock(return_value=json.loads(facts_reply)),
        ),
        patch("nous.handlers.knowledge_extractor.call_background_llm", AsyncMock(return_value=known_reply)),
        patch("nous.handlers.fact_extractor.call_background_llm", AsyncMock(return_value=known_reply)),
        patch("nous.handlers.call_background_llm", AsyncMock(return_value=lesson_reply)),
        patch("nous.api.attachment_store._transcribe_and_ingest_pdf", AsyncMock()),
        tempfile.TemporaryDirectory() as root,
    ):
        # decisions: the links of a new decision, and of one whose text is rewritten
        await brain.record(
            RecordInput(
                description="Run the deploy an hour later",
                confidence=0.8,
                category="architecture",
                stakes="low",
                reasons=[ReasonInput(type="analysis", text="the report lock")],
                session_id="sess-spy",
            )
        )
        await brain.update(decision.id, description="Run the deploy nightly, after the report")
        # the working-note sweep of the session monitor
        monitor = _build(lambda: SessionTimeoutMonitor(MagicMock(), settings, heart=heart))
        monitor._last_wm_sweep = float("-inf")
        await monitor._check_timeouts()
        # facts: a value that replaces another of the same detail, and one about a subject only
        for value in ("HP 400", "Canon 200"):
            await heart.learn(
                FactInput(
                    content=f"The office printer model is {value}",
                    category="technical",
                    subject="office printer",
                    subject_key="office printer",
                    attribute_key="model",
                    entity_keys=["office printer"],
                    confidence=0.9,
                )
            )
        await heart.learn(
            FactInput(
                content="The deploy now runs at two in the morning",
                category="technical",
                subject="deploy",
                confidence=0.9,
            )
        )
        # episodes: the summary with its chunks (main builds the summarizer under episode_summary_enabled)
        summarizer = None
        if "episode_summary_enabled" not in off:
            summarizer = _build(lambda: EpisodeSummarizer(heart, brain, settings, MagicMock(), llm_client=MagicMock()))
            await summarizer.summarize_episode(await episode("spy narrative"), _NARRATIVE, agent_id=agent)
        # facts from an episode, a narrative one and a list-like one (main builds it under fact_extraction_enabled)
        if "fact_extraction_enabled" not in off:
            extractor = _build(lambda: FactExtractor(heart, settings, None, llm_client=MagicMock()))
            told = [
                {"content": "The deploy waits on the nightly report lock", "category": "technical", "confidence": 0.9}
            ]
            await extractor.extract_and_store(
                {"summary": "deploy"},
                str(await episode("spy story")),
                _NARRATIVE,
                candidate_facts=told,
                session_id="sess-spy",
            )
            await extractor.extract_and_store(
                {"summary": "stock"}, str(await episode("spy list")), _LIST, candidate_facts=[], session_id="sess-spy"
            )
        # a correction the owner makes (the monitor checks its own switch)
        layer._monitor._llm_client = MagicMock()
        await layer._monitor.detect_and_extract_correction(
            "No, actually the deploy is weekly, not nightly", "The deploy runs nightly.", "sess-spy"
        )
        # facts kept before older messages are compacted (main builds it under compaction_enabled)
        if "compaction_enabled" not in off:
            snapshot = [{"role": "user", "content": "The nightly report holds a database lock for an hour."}] * 4
            knower = _build(lambda: KnowledgeExtractor(heart, settings, MagicMock(), llm_client=MagicMock()))
            await knower.handle(
                Event(type="conversation_compacting", agent_id=agent, data={"message_snapshot": snapshot})
            )
        # a stored document, and files sent with a message (the runner reads files only under attachments_enabled)
        await ingest_document_text(
            heart, settings, content=_NARRATIVE * 3, source_ref="spy-doc", episode_id=str(await episode("spy doc"))
        )
        if "attachments_enabled" not in off:
            _change(settings, "attachments_dir", root)
            note = Attachment(
                "note.txt", "text/plain", base64.b64encode(_NARRATIVE.encode()).decode(), content_type="text_file"
            )
            await persist_attachment(note, session_id="sess-spy", settings=settings)
            ep = str(await episode("spy files"))
            await maybe_ingest_text_file(heart, settings, note, session_id="sess-spy", episode_id=ep)
            scan = Attachment(
                "scan.pdf", "application/pdf", base64.b64encode(b"%PDF-1.4 no text").decode(), content_type="document"
            )
            await maybe_ingest_pdf(heart, settings, scan, session_id="sess-spy", episode_id=ep, llm_client=MagicMock())
        # task results (the writer checks result_memory_enabled; the reconciler registers the pass only under it)
        writer = _build(lambda: ResultMemoryWriter(heart))
        now = datetime.datetime.now(datetime.UTC)
        for origin, notify in (("sess-spy", False), (None, True)):  # one a conversation asked for, one scheduled
            task = SimpleNamespace(
                id=uuid.uuid4(),
                task="check the deploy",
                result=_NARRATIVE,
                status="completed",
                error=None,
                metadata_={},
                dag_node_id=None,
                worker_id="w1",
                parent_channel=None,
                parent_session_id=origin,
                notify=notify,
                final_outcome=None,
                frame_type=None,
                completed_at=now,
            )
            assert await writer.record(task) == ("written" if "result_memory_enabled" not in off else None)
        if "result_memory_enabled" not in off:
            await _build(lambda: ResultMemoryPass(writer, settings)).run(limit=5)
        # the sleep passes that store: key conflicts, relinks, left conversations, merges
        sleep = _build(lambda: SleepHandler(brain, heart, settings, MagicMock(), llm_client=MagicMock()))
        sleep._episode_summarizer = summarizer
        for phase in (
            sleep._phase_sweep_key_conflicts,
            sleep._phase_relink_open_episodes,
            sleep._phase_recover_abandoned_episodes,
            sleep._phase_cluster_consolidation,
        ):
            await phase({})
        # the end of a conversation
        await layer.end_session(agent, "sess-spy", reflection="The deploy should wait for the report lock.")


# Read even with the parent off, because the reader fetches the value before it looks at the switch; no effect.
READ_BUT_NOT_USED: dict[str, str] = {
    "keyed_fact_leg_k": "read as a default by helpers that get no rows when the leg is off",
    "keyed_fact_leg_k2": "same",
    "keyed_fact_leg_score": "same",
    "mmr_skip_after_ce": "heart.recall reads it while it works out whether MMR is blocked, before it reads mmr_enabled",
    "spreading_budget_enabled": "asked on every recall, then it cuts only rows found by links, and there are none",
    "spreading_query_gate_order_only": "read to pick between two empty maps when the gate is off",
    "query_expansion_original_weighted": "heart.recall reads it before it asks whether there are extra wordings",
    "abandoned_recovery_mark_age_days": "the recovery pass reads all its values before it looks at the retire switch",
}


def _depth(key: str) -> int:
    """How many switches deep a switch is: 0 when no row makes it depend on anything."""
    row = next((r for r in registry.SETTINGS if r.key == key), None)
    return 0 if row is None or not row.depends_on else 1 + max(_depth(p) for p in row.depends_on)


@pytest.mark.postgres_only
async def test_every_added_key_is_read_after_start_and_only_with_its_parents_on(db, mock_embeddings):
    seen = await _workload(db, mock_embeddings)
    unread = {s.key for s in CHECKED if s.key not in seen}
    assert unread == set(UNREACHED), (
        f"read after start but still listed: {sorted(set(UNREACHED) - unread)}; "
        "never read after start (copied at start, or a path the run does not reach): "
        f"{sorted(unread - set(UNREACHED))}"
    )
    # A parent is a switch the child does nothing without. One run per depth of parent, with every parent of that
    # depth off and the rest on, so a child's other switches are on and cannot be what hides it. A child read with
    # its parent off has the wrong parent.
    parents = {p for s in CHECKED for p in s.depends_on}
    still_read: set[str] = set()
    for depth in sorted({_depth(p) for p in parents}):
        off = frozenset(p for p in parents if _depth(p) == depth)
        reached = await _workload(db, mock_embeddings, off)
        wrong = {s.key for s in CHECKED if s.key in seen and s.key in reached and off & set(s.depends_on)}
        assert not wrong - set(READ_BUT_NOT_USED), f"read although a parent is off ({sorted(off)}): {sorted(wrong)}"
        still_read |= wrong
    assert still_read == set(READ_BUT_NOT_USED), f"listed but not read: {sorted(set(READ_BUT_NOT_USED) - still_read)}"
