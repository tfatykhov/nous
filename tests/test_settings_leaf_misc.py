"""Settings to UI, Phase 1a: the remaining recall settings reach the next call of the function that reads them. Each
reader is built once over one Settings object, called, the key changed with ``AutonomyStore._set`` (what
``set_setting`` runs after its commit), then called again; the assertion pins what the reader returned or did. Each test
names the mutant it kills: the reader using a value captured before the change."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

from nous.api.retrieval_pipeline import _score_memory_neighbor
from nous.autonomy.store import AutonomyStore
from nous.brain.brain import Brain
from nous.brain.schemas import NeighborResult
from nous.cognitive.frames import FrameEngine
from nous.cognitive.schemas import CarriedFrame
from nous.config import Settings
from nous.handlers.episode_summarizer import EpisodeSummarizer
from nous.handlers.session_monitor import SessionTimeoutMonitor
from tests.test_brain import _record_input
from tests.test_frames import SEED_FRAMES


def _set(settings: Settings, key: str, value) -> None:
    AutonomyStore(None, settings)._set(key, value)


# ---- Brain._record -------------------------------------------------------------------------------------------------


async def test_record_reads_the_calibration_factor_at_each_call(db, session):
    # mutant: confidence_calibration_factor copied in Brain.__init__
    settings = Settings(_env_file=None, agent_id=f"test-leaf-{uuid.uuid4().hex[:8]}", confidence_calibration_factor=1.0)
    brain = Brain(database=db, settings=settings)
    try:
        assert (await brain.record(_record_input(confidence=0.8), session=session)).confidence == 0.8
        _set(settings, "confidence_calibration_factor", 0.5)
        assert (await brain.record(_record_input(confidence=0.8), session=session)).confidence == 0.4
    finally:
        await brain.close()


# ---- graph neighbour scoring ---------------------------------------------------------------------------------------


def _neighbor(*, method: str, relation: str = "supports") -> NeighborResult:
    return NeighborResult(
        id=uuid.uuid4(),
        node_type="fact",
        description="n",
        edge_relation=relation,
        edge_weight=0.8,
        created_at=datetime.now(UTC),
        extraction_method=method,
    )


def test_neighbor_scoring_reads_the_edge_weights_at_each_call():
    # mutant: graph_inferred_edge_penalty / graph_associative_edge_multiplier captured before the call
    settings = Settings(_env_file=None, graph_neighbor_seed_score_enabled=False, graph_recall_decay=1.0)
    inferred, associative = _neighbor(method="inferred"), _neighbor(method="co_mention")
    assert _score_memory_neighbor(inferred, settings) == 0.8
    assert _score_memory_neighbor(associative, settings) == 0.8
    _set(settings, "graph_inferred_edge_penalty", 0.5)
    assert _score_memory_neighbor(inferred, settings) == 0.4
    _set(settings, "graph_associative_edge_multiplier", 0.25)
    assert _score_memory_neighbor(associative, settings) == 0.2


# ---- frames --------------------------------------------------------------------------------------------------------


def test_frame_rules_read_their_switches_at_each_call():
    # mutant: frame_context_enabled / frame_carry_enabled copied in FrameEngine.__init__
    settings = Settings(_env_file=None, frame_context_enabled=False, frame_carry_enabled=False)
    engine = FrameEngine(MagicMock(), settings)
    offer = "Done. Want me to deploy it?"
    carried = CarriedFrame(frame_id="debug", strength=3, turns=1)
    assert engine._referent_frame(SEED_FRAMES, "yes please", None, 0, offer) is None
    assert engine._carried_frame(SEED_FRAMES, "thanks", 0, carried) is None
    _set(settings, "frame_context_enabled", True)
    assert engine._referent_frame(SEED_FRAMES, "yes please", None, 0, offer).id == "task"
    _set(settings, "frame_carry_enabled", True)
    frame, _confidence = engine._carried_frame(SEED_FRAMES, "thanks", 0, carried)
    assert frame.id == "debug"


# ---- EpisodeSummarizer ---------------------------------------------------------------------------------------------


async def test_the_summarizer_reads_its_sizes_at_each_call():
    # mutant: transcript_max_chars / episode_summary_max_chunks / candidate_facts_stable_limit captured before the call
    settings = Settings(_env_file=None, extraction_coverage_broadened=True)
    summarizer = EpisodeSummarizer(MagicMock(), None, settings, None, llm_client=MagicMock())
    fed: list[str] = []

    async def summarize(transcript, *args, **kwargs):
        fed.append(transcript)
        facts = [{"subject": f"s{len(fed)}-{i}", "content": "c", "category": "concept"} for i in range(10)]
        return {"title": "T", "summary": "S", "candidate_facts": facts}

    summarizer._summarize_single = summarize
    transcript = "\n\n".join(f"turn {i} " + "x" * 990 for i in range(12))  # about 12,000 characters

    async def run() -> dict:
        fed.clear()
        return await summarizer._generate_summary(transcript)

    await run()
    assert len(fed) == 1  # under the default 16,000 characters: one piece
    _set(settings, "transcript_max_chars", 3000)
    merged = await run()
    assert len(fed) == 4 and max(map(len, fed)) <= 3000  # cut into pieces, four kept (the default)
    assert len(merged["candidate_facts"]) == 15  # 40 undated facts, the default cap
    _set(settings, "episode_summary_max_chunks", 2)
    await run()
    assert len(fed) == 2
    _set(settings, "candidate_facts_stable_limit", 3)
    assert len((await run())["candidate_facts"]) == 3


# ---- SessionTimeoutMonitor -----------------------------------------------------------------------------------------


async def test_the_session_monitor_reads_its_timeouts_at_each_check():
    # mutant: session_idle_timeout / sleep_timeout copied in __init__ or start()
    settings = Settings(_env_file=None, NOUS_SESSION_TIMEOUT=1800, NOUS_SLEEP_TIMEOUT=7200)
    bus = MagicMock()
    bus.emit = AsyncMock()
    monitor = SessionTimeoutMonitor(bus, settings)
    monitor._close_expired = AsyncMock(return_value=True)
    ten_minutes_ago = time.monotonic() - 600
    monitor._last_activity["s1"] = ten_minutes_ago
    monitor._global_last_activity = ten_minutes_ago

    await monitor._check_timeouts()
    assert monitor._close_expired.await_count == 0 and "s1" in monitor._last_activity
    _set(settings, "session_idle_timeout", 300)
    await monitor._check_timeouts()
    assert monitor._close_expired.await_count == 1 and "s1" not in monitor._last_activity
    assert not bus.emit.await_count  # ten minutes is under the two-hour sleep timeout
    _set(settings, "sleep_timeout", 300)
    await monitor._check_timeouts()
    assert [call.args[0].type for call in bus.emit.await_args_list] == ["sleep_started"]
