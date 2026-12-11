"""Settings to UI, Phase 1a: each recall key set in place (by the store's own apply) reaches the NEXT call of the
function that reads it. Each reader is built once over one Settings object, called, the key changed with
``AutonomyStore._set`` (what ``set_setting`` does after its commit), then called again; the assertion pins what the
reader did (a leg called or not, the limit it was handed, the list a stage was given), never getattr on Settings.
Each test names the mutant it kills: the reader using a value captured before the change."""

from __future__ import annotations

import datetime
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from nous.api import retrieval_pipeline as rp
from nous.api.retrieval_pipeline import PipelineResult, PipelineStats
from nous.api.tools import create_nous_tools
from nous.autonomy.store import AutonomyStore
from nous.config import Settings
from nous.heart.date_window import DateWindow
from nous.heart.facts import FactManager
from nous.heart.heart import Heart
from nous.heart.schemas import FactSummary, RecallResult
from nous.runtime_config import RuntimeConfig


def _set(settings: Settings, key: str, value) -> None:
    AutonomyStore(None, settings)._set(key, value)


@pytest.fixture(autouse=True)
def _reset_runtime_config():
    RuntimeConfig.reset()
    yield
    RuntimeConfig.reset()


# ---- Heart._recall -------------------------------------------------------------------------------------------------


def _heart(**over) -> Heart:
    settings = Settings(_env_file=None, mmr_skip_after_ce=False, **over)
    embeddings = AsyncMock()
    embeddings.embed = AsyncMock(return_value=[1.0, 0.0, 0.0])
    heart = Heart(MagicMock(), settings, embeddings)

    def facts(*args, **kwargs):
        return [
            FactSummary(id=uuid4(), content="f1", subject="s", category="c", confidence=0.8, active=True, score=0.9),
            FactSummary(id=uuid4(), content="f2", subject="s", category="c", confidence=0.7, active=True, score=0.5),
        ]

    heart.facts.search = AsyncMock(side_effect=facts)
    for manager in (heart.episodes, heart.procedures, heart.censors):
        manager.search = AsyncMock(return_value=[])
    return heart


async def test_heart_recall_reads_the_cross_encoder_keys_at_each_call():
    # mutant: cross_encoder_max_candidates / cross_encoder_order_only captured at Heart construction
    heart = _heart(cross_encoder_enabled=True, mmr_enabled=False)
    ce = AsyncMock(side_effect=lambda query, candidates, text_fn, **kw: candidates)
    with patch("nous.heart.heart.CROSS_ENCODER_AVAILABLE", True), patch("nous.heart.heart.cross_encoder_rerank", ce):
        await heart._recall("q", 1, None, AsyncMock())
        assert len(ce.call_args.kwargs["candidates"]) == 2  # reranked before the cut to limit=1
        assert ce.call_args.kwargs["max_candidates"] == 30
        _set(heart.settings, "cross_encoder_max_candidates", 5)
        await heart._recall("q", 1, None, AsyncMock())
        assert ce.call_args.kwargs["max_candidates"] == 5
        _set(heart.settings, "cross_encoder_order_only", True)
        await heart._recall("q", 1, None, AsyncMock())
        assert len(ce.call_args.kwargs["candidates"]) == 1  # order only: the reranker sees the selected row alone


async def test_heart_recall_reads_cross_encoder_enabled_at_each_call():
    # Phase 1b. mutants: captured at Heart construction / read from a RuntimeConfig override while the store owns it
    runtime = RuntimeConfig.get()
    runtime.set_cross_encoder_enabled(False)
    runtime.store = SimpleNamespace(settings_apply=True)
    heart = _heart(cross_encoder_enabled=False, mmr_enabled=False)
    ce = AsyncMock(side_effect=lambda query, candidates, text_fn, **kw: candidates)
    with patch("nous.heart.heart.CROSS_ENCODER_AVAILABLE", True), patch("nous.heart.heart.cross_encoder_rerank", ce):
        await heart._recall("q", 1, None, AsyncMock())
        assert not ce.called
        _set(heart.settings, "cross_encoder_enabled", True)
        await heart._recall("q", 1, None, AsyncMock())
        assert ce.called


def test_the_search_resolvers_read_the_shared_settings_at_each_call():
    # Phase 1b. mutants: a resolver reads a fresh Settings, or a RuntimeConfig override, while the store owns the key
    from nous.config import register_shared_settings
    from nous.heart.search import _resolve_rrf_k, _resolve_vector_weight

    runtime = RuntimeConfig.get()
    runtime.set_vector_weight(0.2)
    runtime.set_rrf_k(7)
    runtime.store = SimpleNamespace(settings_apply=True)
    settings = Settings(_env_file=None)
    register_shared_settings(settings)
    try:
        assert (_resolve_vector_weight(), _resolve_rrf_k()) == (0.7, 60)
        _set(settings, "vector_weight", 0.4)
        _set(settings, "rrf_k", 25)
        assert (_resolve_vector_weight(), _resolve_rrf_k()) == (0.4, 25)
    finally:
        register_shared_settings(None)


async def test_heart_recall_reads_mmr_enabled_at_each_call():
    # mutant: mmr_enabled captured at Heart construction
    heart = _heart(cross_encoder_enabled=False, mmr_enabled=False)
    fetch = AsyncMock(return_value={})
    mmr = MagicMock(side_effect=lambda candidates, *a, **kw: [RecallResult(type="fact", id=uuid4(), summary="x")])
    with patch("nous.heart.heart.mmr_rerank", mmr), patch("nous.heart.heart.batch_fetch_embeddings", fetch):
        await heart._recall("q", 10, None, AsyncMock())
        assert not fetch.called
        _set(heart.settings, "mmr_enabled", True)
        await heart._recall("q", 10, None, AsyncMock())
        assert fetch.called


# ---- run_recall_pipeline and its stages ----------------------------------------------------------------------------


class _Parser:
    def __init__(self) -> None:
        self.calls = 0

    async def parse(self, query, today):
        self.calls += 1
        return DateWindow(start=datetime.date(2026, 4, 1), end=datetime.date(2026, 4, 30))


def _pipeline_env():
    heart = MagicMock()
    heart.agent_id = "test-leaf"
    heart.recall = AsyncMock(return_value=[RecallResult(type="fact", id=str(uuid4()), summary="a fact", score=0.9)])
    heart.date_window_parser = _Parser()
    heart.facts.entity_key_vocabulary = AsyncMock(return_value=set())
    brain = MagicMock()
    brain.agent_id = "test-leaf"
    brain.query = AsyncMock(return_value=[])
    brain.neighbors = AsyncMock(return_value=[])
    return heart, brain


async def test_the_pipeline_reads_its_leg_switches_and_the_chunk_allotment_at_each_call(monkeypatch):
    # mutant: any of the six keys read once (e.g. at import or before the first call) instead of per call
    settings = Settings(
        _env_file=None,
        episode_chunks_enabled=True,
        graph_recall_enabled=False,
        cross_type_linking_enabled=False,
        spreading_activation_enabled="false",
        contradiction_detection=False,
    )
    heart, brain = _pipeline_env()
    chunks = AsyncMock(return_value=[])
    boost = AsyncMock(side_effect=lambda brain, results, **kw: results)
    history = AsyncMock(side_effect=lambda heart, results, n, **kw: results)
    monkeypatch.setattr(rp, "_search_episode_chunks", chunks)
    monkeypatch.setattr(rp, "_apply_graph_adjacency_boost", boost)
    monkeypatch.setattr(rp, "_attach_merge_history", history)

    async def run():
        await rp.run_recall_pipeline(query="what changed in April?", heart=heart, brain=brain, settings=settings)

    await run()
    assert heart.date_window_parser.calls == 0 and heart.recall.call_args.kwargs["date_window"] is None
    assert not heart.facts.entity_key_vocabulary.called
    assert not boost.called and not history.called
    assert chunks.call_args.kwargs["limit"] == 10

    for key, value in [
        ("date_leg_enabled", True),
        ("keyed_fact_leg_enabled", True),
        ("graph_adjacency_boost_enabled", True),
        ("recall_merge_history_enabled", True),
        ("episode_chunk_recall_limit", 25),
    ]:
        _set(settings, key, value)
    await run()
    assert heart.date_window_parser.calls == 1 and heart.recall.call_args.kwargs["date_window"] is not None
    assert heart.facts.entity_key_vocabulary.called
    assert boost.called and history.called
    assert chunks.call_args.kwargs["limit"] == 25


async def test_the_chunk_search_reads_chunk_hybrid_search_enabled_at_each_call(monkeypatch):
    # mutant: chunk_hybrid_search_enabled captured before the call
    settings = Settings(_env_file=None)
    heart = MagicMock()
    heart._embeddings = None  # the vector path returns [] without a query; the hybrid path still searches keywords

    @asynccontextmanager
    async def session():
        yield MagicMock()

    heart.db.session = session
    hybrid = AsyncMock(return_value=[])
    monkeypatch.setattr("nous.heart.search.hybrid_search", hybrid)

    async def search() -> set[str]:
        attempted: set[str] = set()
        await rp._search_episode_chunks(heart, "q", "agent", 5, settings=settings, attempted=attempted)
        return attempted

    assert await search() == set() and not hybrid.called
    _set(settings, "chunk_hybrid_search_enabled", True)
    assert await search() == {"chunk"} and hybrid.called


# ---- FactManager._search ---------------------------------------------------------------------------------------------


class _Stop(Exception):
    """Raised by the stubbed primary search once it has seen its arguments."""


async def test_fact_search_reads_date_leg_inline_rrf_at_each_call(monkeypatch):
    # mutant: date_leg_inline_rrf captured at FactManager construction
    settings = Settings(_env_file=None)
    embeddings = AsyncMock()
    embeddings.embed = AsyncMock(return_value=[1.0, 0.0])
    facts = FactManager(MagicMock(), embeddings, "agent", settings=settings)
    monkeypatch.setattr(facts, "_date_window_leg", AsyncMock(return_value=[(uuid4(), 1.0)]))
    primary = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr("nous.heart.facts.hybrid_search", primary)
    window = DateWindow(start=datetime.date(2026, 4, 1), end=datetime.date(2026, 4, 30))

    async def search() -> dict:
        with pytest.raises(_Stop):
            await facts._search("q", 5, None, True, None, AsyncMock(), date_window=window)
        return primary.call_args.kwargs

    assert "date_ranked" not in await search()  # fused after the primary search
    _set(settings, "date_leg_inline_rrf", True)
    assert "date_ranked" in await search()  # fused inside it


# ---- recall_deep (create_nous_tools._search_memory) ----------------------------------------------------------------


async def test_recall_deep_reads_recall_include_parent_episodes_at_each_call(monkeypatch):
    # mutant: recall_include_parent_episodes captured when the tools are created
    settings = Settings(_env_file=None)
    brain, heart = MagicMock(), MagicMock()
    brain.agent_id = heart.agent_id = "test-leaf"
    heart._residual_activator = None
    results = [PipelineResult(id=uuid4(), type="fact", description="the deploy uses blue/green", score=0.9)]
    monkeypatch.setattr(rp, "run_recall_pipeline", AsyncMock(return_value=(results, PipelineStats())))
    parents = AsyncMock(return_value=[])
    monkeypatch.setattr("nous.api.tools._fetch_parent_episodes_for_facts", parents)
    recall_deep = create_nous_tools(brain, heart, settings)["recall_deep"]

    await recall_deep(query="deploy", memory_types=["fact"])
    assert not parents.called
    _set(settings, "recall_include_parent_episodes", True)
    await recall_deep(query="deploy", memory_types=["fact"])
    assert parents.called
