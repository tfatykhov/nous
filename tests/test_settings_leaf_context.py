"""Settings to UI, Phase 1a: the recall settings ContextEngine reads reach its next call. Each test builds the engine
once, calls the reader, applies the new value with the store's own in-place apply (``AutonomyStore._set``, what
``set_setting`` runs after its commit) and calls the same reader again. A value copied at construction or captured
before the first call would leave the second output unchanged."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from nous.autonomy.store import AutonomyStore
from nous.cognitive.context import ContextEngine, ContextSection
from nous.cognitive.schemas import FrameSelection
from nous.config import Settings
from tests.test_context_untagged_episode_cap import EPISODES
from tests.test_preturn_fact_injection import GOLDEN_FACTS, LONG, FakeFact

FRAME = FrameSelection(
    frame_id="question", frame_name="Question", description="test", confidence=0.9, match_method="pattern"
)


def _set(settings: Settings, key: str, value) -> None:
    AutonomyStore(None, settings)._set(key, value)


def _engine(**values) -> tuple[ContextEngine, Settings]:
    """The engine and the Settings object it was handed (the store sets values on that object)."""
    brain = AsyncMock()
    brain.embeddings = MagicMock()
    brain.query.return_value = []
    heart = AsyncMock()
    heart.search_facts.return_value = []
    heart.list_censors.return_value = []
    heart.list_facts_by_category.return_value = []
    heart.get_working_memory.return_value = None
    heart.search_episodes.return_value = []
    heart.list_episodes.return_value = []
    heart.list_procedures.return_value = ([], 0)
    heart.get_superseded_contents.return_value = {}
    settings = Settings(_env_file=None, **values)
    return ContextEngine(brain, heart, settings, identity_prompt=""), settings


async def _section(engine: ContextEngine, label: str, text: str = "what do we know about the long one?") -> str | None:
    result = await engine.build(agent_id="a", session_id="s", input_text=text, frame=FRAME)
    return next((s.content for s in result.sections if s.label == label), None)


# ---- pure readers --------------------------------------------------------------------------------------------------


def test_relevance_filter_reads_its_switch_and_ratio_at_each_call():
    # mutant: relevance_floor_enabled / relevance_drop_ratio copied in __init__
    engine, settings = _engine(relevance_floor_enabled=False)
    items = [SimpleNamespace(score=s, id=str(s)) for s in (0.95, 0.92, 0.50, 0.48, 0.45)]
    assert len(engine._apply_relevance_filter(list(items), "decision")) == 5
    _set(settings, "relevance_floor_enabled", True)
    assert len(engine._apply_relevance_filter(list(items), "decision")) == 5  # 0.50 >= 0.92 * 0.5: no gap cut
    _set(settings, "relevance_drop_ratio", 0.6)
    assert len(engine._apply_relevance_filter(list(items), "decision")) == 2  # 0.50 < 0.92 * 0.6: cut


def test_staleness_penalty_reads_its_switch_and_half_life_at_each_call():
    # mutant: staleness_penalty_enabled / staleness_half_life_days copied in __init__
    engine, settings = _engine(staleness_penalty_enabled=False)
    old = SimpleNamespace(score=0.8, created_at=datetime.now(UTC) - timedelta(days=14), category=None)
    assert engine._apply_staleness_penalty([old])[0].score == 0.8
    _set(settings, "staleness_penalty_enabled", True)
    assert abs(engine._apply_staleness_penalty([old])[0].score - 0.8 * 0.5 ** (14 / 30)) < 0.01
    _set(settings, "staleness_half_life_days", 14)
    assert abs(engine._apply_staleness_penalty([old])[0].score - 0.4) < 0.01


def test_format_facts_reads_its_cap_at_each_call():
    # mutant: fact_format_max_chars copied in __init__
    engine, settings = _engine()
    fact = FakeFact(content=LONG, subject="s")
    assert "midpoint marker..." in engine._format_facts([fact])  # cut at 200
    _set(settings, "fact_format_max_chars", 1000)
    assert LONG in engine._format_facts([fact])


# ---- through build -------------------------------------------------------------------------------------------------


async def test_build_reads_full_top_n_at_each_turn():
    # mutant: fact_format_full_top_n captured before the turn
    engine, settings = _engine()
    engine._heart.search_facts.return_value = list(GOLDEN_FACTS)
    assert LONG not in await _section(engine, "Relevant Facts")
    _set(settings, "fact_format_full_top_n", 1)
    assert LONG in await _section(engine, "Relevant Facts")


async def test_build_reads_the_pin_count_at_each_turn():
    # mutant: fact_pin_top_k captured before the turn
    engine, settings = _engine()
    # the search's first hit scores low, so the relevance gap cuts it unless it is pinned
    engine._heart.search_facts.return_value = [
        FakeFact(content="first hit, low score", subject="a", id="f0", score=0.1),
        *(FakeFact(content=f"fact {i}", subject=f"s{i}", id=f"f{i}", score=0.9 - 0.01 * i) for i in range(1, 5)),
    ]
    assert "first hit" not in await _section(engine, "Relevant Facts")
    _set(settings, "fact_pin_top_k", 1)
    assert "first hit" in await _section(engine, "Relevant Facts")


async def test_build_reads_the_catalog_switch_at_each_turn():
    # mutant: proc_catalog_enabled captured at construction
    engine, settings = _engine(proc_catalog_enabled=False)
    engine._heart.list_procedures.return_value = (
        [SimpleNamespace(id="p", name="release", domain="ops", description="how to release")],
        1,
    )
    assert await _section(engine, "Procedure Catalog") is None
    _set(settings, "proc_catalog_enabled", True)
    assert "release" in await _section(engine, "Procedure Catalog")


async def test_build_reads_the_profile_switches_at_each_turn():
    # mutant: profile_card_enabled / profile_core_enabled / profile_recency_enabled captured at construction
    engine, settings = _engine()

    async def by_category(*_args, **kwargs):
        if kwargs.get("require_tag"):
            return [FakeFact(content="core fact", id="c", score=0.5)]
        if kwargs.get("learned_within_days"):
            return []
        return [FakeFact(content="low fact", id="l", score=0.2), FakeFact(content="high fact", id="h", score=0.9)]

    engine._heart.list_facts_by_category.side_effect = by_category
    assert await _section(engine, "User Profile") == "- low fact [confidence: 1.00]\n- high fact [confidence: 1.00]"
    _set(settings, "profile_recency_enabled", True)  # sorts by score
    assert await _section(engine, "User Profile") == "- high fact [confidence: 1.00]\n- low fact [confidence: 1.00]"
    _set(settings, "profile_core_enabled", True)
    assert await _section(engine, "User Profile") == "- core fact [confidence: 1.00]"
    card = ContextSection(priority=1, label="User Profile", content="- card line", token_estimate=3)
    engine._profile_card_section = AsyncMock(return_value=(card, set()))
    _set(settings, "profile_card_enabled", True)
    assert await _section(engine, "User Profile") == "- card line"


async def test_build_reads_the_profile_intent_leg_switch_at_each_turn():
    # mutant: profile_intent_leg_enabled captured at construction
    engine, settings = _engine()

    async def search_facts(*_args, **kwargs):
        if kwargs.get("include_categories"):
            return [FakeFact(content="Works on the dashboard on weekdays", subject="work", id="leg", score=0.9)]
        return []

    engine._heart.search_facts.side_effect = search_facts
    text = "what about the dashboard?"
    assert await _section(engine, "Session Profile", text) is None
    _set(settings, "profile_intent_leg_enabled", True)
    assert "Works on the dashboard" in await _section(engine, "Session Profile", text)


async def test_build_reads_the_backstop_switch_at_each_turn():
    # mutant: recall_backstop_enabled captured at construction
    engine, settings = _engine()
    assert await _section(engine, "Memory Retrieval Notice") is None
    _set(settings, "recall_backstop_enabled", True)
    assert "recall_deep" in await _section(engine, "Memory Retrieval Notice")


async def test_build_reads_the_procedure_body_cap_at_each_turn():
    # mutant: proc_recommended_body_max_chars captured at construction
    engine, settings = _engine(proc_selection_graph_primary=True)
    body = "step " * 200  # 1000 characters
    procedure = SimpleNamespace(
        id="p", name="release", domain="ops", description="how to release", implementation_notes=[body], tags=["skill"]
    )
    engine._select_procedures = AsyncMock(return_value=[procedure])
    assert body.strip() in await _section(engine, "Recommended Procedures")
    _set(settings, "proc_recommended_body_max_chars", 300)
    shown = await _section(engine, "Recommended Procedures")
    assert body.strip() not in shown and "call get_procedure('release')" in shown


async def test_build_reads_the_untagged_episode_cap_at_each_turn():
    # mutant: context_episode_untagged_diversity_cap captured at construction
    engine, settings = _engine()
    engine._heart.search_episodes.return_value = list(EPISODES)
    text = "what did we decide last week?"
    assert (await _section(engine, "Past Episodes", text)).count("\n") == 2  # two untagged and the tagged one
    _set(settings, "context_episode_untagged_diversity_cap", 4)
    assert (await _section(engine, "Past Episodes", text)).count("\n") == 4
