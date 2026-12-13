"""W on, exact-day switch off: the sleep and sweep paths behave exactly as main 6403948b.

With ``temporal_exact_day_dates_enabled`` false, the W phase-2 branches add no query on F031's destructive path,
write main's event payloads (no ``downgraded_temporal``, ``cluster_count`` or ``protected_fact_ids``) and no
``f031_period_skip``, ``key_sweep_keep_both`` or ``mixed_periods`` record, and the prompts stay byte-identical.
Each test also runs with the switch on as a control, so a flag that never reached the code cannot pass vacuously.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from nous.handlers.sleep_handler import SleepHandler
from nous.storage.models import Event, Fact
from tests.test_extraction_exact_day_rule import (
    test_w_prompts_with_the_switch_off_are_byte_identical_to_main as _extraction_prompt_pins,
)
from tests.test_w_moves_write import (
    test_the_classifier_offers_a_correction_only_with_the_switch_on as _classifier_prompt_pins,
)

W = {"temporal_extraction_enabled": True, "temporal_intervals_enabled": True}
# Main 6403948b's payload keys (git show 6403948b:nous/handlers/sleep_handler.py), literal on purpose.
F031_MAIN_KEYS = {
    "raw_action",
    "applied_action",
    "confidence",
    "downgraded_by_floor",
    "downgraded_due_to_missing_content",
    "downgraded_tier1",
    "merged_content_present",
    "fact1_id",
    "fact2_id",
    "reason",
}
F027_MAIN_KEYS = {
    "subject",
    "source_fact_ids",
    "source_count",
    "merged_content",
    "merged_fact_id",
    "confidence",
    "refuse_reason",
    "outcome",
}
F027_MAIN_KEYS_ABORT = F027_MAIN_KEYS | {"learned_fact_id"}
SWITCH_ONLY_EVENTS = ("f031_period_skip", "key_sweep_keep_both")
MERGED = "The user's staff, phone and desk, merged into one."


def _vec(sim: float) -> list[float]:
    v = [0.0] * 1536
    v[1500], v[1501] = sim, math.sqrt(1.0 - sim**2)
    return v


@pytest.fixture
async def w(heart, monkeypatch):
    """An own agent, W on, the switch set per test on both settings readers, and the sleep events recorded."""
    agent = f"test-w-off-{uuid4()}"
    saved = heart.agent_id, heart.facts.agent_id, heart.facts._settings
    heart.agent_id = heart.facts.agent_id = agent
    brain = SimpleNamespace(emit_event=AsyncMock())

    def configure(switch: bool) -> SleepHandler:
        settings = heart.facts._settings.model_copy(
            update={
                **W,
                "temporal_exact_day_dates_enabled": switch,
                "temporal_supersession_enabled": False,
                "cluster_consolidation_min_facts": 3,
                "cluster_consolidation_max_facts": 10,
            }
        )
        heart.facts._settings = settings
        monkeypatch.setattr(heart, "settings", settings)
        return SleepHandler(brain, heart, settings, MagicMock(), llm_client=object())

    async def add(content: str, subject: str = "user details", sim: float | None = None, **cols) -> Fact:
        async with heart.db.session() as s:
            row = Fact(
                id=uuid4(),
                agent_id=agent,
                subject=subject,
                content=content,
                active=True,
                learned_at=datetime.now(UTC),
                embedding=None if sim is None else _vec(sim),
                **cols,
            )
            s.add(row)
            await s.commit()
            return row

    def payloads(event_type: str) -> list[dict]:
        return [c.args[1] for c in brain.emit_event.call_args_list if c.args[0] == event_type]

    async def stored(event_type: str) -> int:
        async with heart.db.session() as s:
            q = select(func.count()).where(Event.agent_id == agent, Event.event_type == event_type)
            return (await s.execute(q)).scalar_one()

    try:
        yield SimpleNamespace(agent=agent, configure=configure, add=add, payloads=payloads, stored=stored)
    finally:
        heart.agent_id, heart.facts.agent_id, heart.facts._settings = saved
        async with heart.db.session() as s:
            for table in ("heart.facts", "brain.graph_edges", "nous_system.events"):
                await s.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": agent})
            await s.commit()


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [False, True], ids=["switch_off", "switch_on"])
@pytest.mark.parametrize("action", ["SUPERSEDE_A", "SUPERSEDE_B", "MERGE", "REMOVE_A", "KEEP_BOTH"])
async def test_f031_reads_each_pair_once_and_writes_mains_payload(heart, w, monkeypatch, switch, action):
    """Off: one current_pair read per pair, as on main, also for a destructive verdict. On (control): a destructive
    verdict reads the pair again, and the payload carries downgraded_temporal. An undated pair, judged either way."""
    handler = w.configure(switch)
    await w.add("Tim lives in Paris.", subject="Tim home", sim=1.0)
    await w.add("Tim lives in Paris, France.", subject="Tim home", sim=0.9)
    verdict = {"action": action, "confidence": 0.99, "reason": "stub", "merged_content": "Tim lives in Paris."}
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", AsyncMock(return_value=verdict))
    reads = AsyncMock(wraps=heart.facts.current_pair)
    monkeypatch.setattr(heart.facts, "current_pair", reads)

    assert await handler._phase_resolve_contradictions({}) is True
    (payload,) = w.payloads("f031_contradiction_resolution")
    assert payload["applied_action"] == action
    destructive = action != "KEEP_BOTH"
    assert reads.await_count == (2 if switch and destructive else 1)
    assert set(payload) == (F031_MAIN_KEYS | {"downgraded_temporal"} if switch else F031_MAIN_KEYS)
    for event_type in SWITCH_ONLY_EVENTS:
        assert await w.stored(event_type) == 0


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [False, True], ids=["switch_off", "switch_on"])
async def test_f031_candidates_write_no_skip_record_with_the_switch_off(heart, w, switch):
    """Two stays in different months: on, skipped with a record; off, a candidate as on main, and no record."""
    w.configure(switch)
    await w.add("The user stayed in Lima in February 2026.", subject="Lima trips", sim=1.0)
    await w.add("The user stayed in Lima again in May 2026.", subject="Lima trips", sim=0.9)
    assert len(await heart.facts.find_contradiction_candidates(limit=10)) == (0 if switch else 1)
    assert await w.stored("f031_period_skip") == int(switch)


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [False, True], ids=["switch_off", "switch_on"])
async def test_the_keyed_sweep_supersedes_as_main_and_records_nothing(heart, w, monkeypatch, switch):
    """S off, two keyed moves judged an UPDATE: off, main's supersession and no record; on, both kept, recorded."""
    w.configure(switch)
    slot = {"subject_key": "acme office", "attribute_key": "location"}
    quito = await w.add("The Acme office moved to Quito.", valid_from=date(2026, 1, 15), **slot)
    bogota = await w.add("The Acme office moved to Bogota.", valid_from=date(2026, 7, 1), **slot)
    update_new = {"relation": "UPDATE", "current_fact": "new", "confidence": 0.9}
    monkeypatch.setattr(heart.facts, "_classify_fact_pair", AsyncMock(return_value=update_new))
    monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: True)
    replaced = await heart.facts.resolve_key_conflict_pair(quito.id, bogota.id, quito.content, bogota.content)
    assert replaced is not switch
    assert await w.stored("key_sweep_keep_both") == int(switch)
    assert await w.stored("f031_period_skip") == 0


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [False, True], ids=["switch_off", "switch_on"])
@pytest.mark.parametrize(
    ("judge", "outcome", "keys"),
    [
        ({"should_merge": True, "merged_content": MERGED, "confidence": 0.9}, "merged", F027_MAIN_KEYS),
        ({"should_merge": False, "refuse_reason": "no", "confidence": 0.9}, "llm_refused", F027_MAIN_KEYS),
        (
            {"should_merge": True, "merged_content": MERGED, "confidence": 0.9},
            "merge_confirmed_third_fact",
            F027_MAIN_KEYS_ABORT,
        ),
    ],
    ids=["merged", "refused", "abort"],
)
async def test_f027_writes_mains_payload_at_every_emit_site(heart, w, monkeypatch, switch, judge, outcome, keys):
    """An undated cluster reaches every site either way. Off: main's keys. On (control): cluster_count too."""
    handler = w.configure(switch)
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", AsyncMock(return_value=judge))
    if outcome == "merge_confirmed_third_fact":
        monkeypatch.setattr(handler, "_merge_abort_outcome", AsyncMock(return_value=outcome))
    for content in ("The user's staff are two engineers.", "The user's phone is a Pixel.", "The desk faces east."):
        await w.add(content)
    assert await handler._phase_cluster_consolidation({}) is True
    (payload,) = w.payloads("f027_cluster_merge")
    assert payload["outcome"] == outcome
    assert set(payload) == (keys | {"cluster_count"} if switch else keys)


@pytest.mark.postgres_only
async def test_f027_merges_a_dated_cluster_as_main_with_the_switch_off(heart, w, monkeypatch):
    """Dated moves the switch would protect: off, merged whole with main's payload, never a mixed_periods skip."""
    handler = w.configure(False)
    judge = AsyncMock(return_value={"should_merge": True, "merged_content": MERGED, "confidence": 0.9})
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", judge)
    for city, day in (("Quito", date(2026, 1, 10)), ("Bogota", date(2026, 3, 1)), ("Lima", date(2026, 5, 1))):
        await w.add(f"The user moved to {city}.", valid_from=day)
    assert await handler._phase_cluster_consolidation({}) is True
    (payload,) = w.payloads("f027_cluster_merge")
    assert (payload["outcome"], payload["source_count"], set(payload)) == ("merged", 3, F027_MAIN_KEYS)
    assert judge.await_count == 1


@pytest.mark.parametrize("switch", [False, None], ids=["switch_off", "switch_absent"])
def test_extraction_prompts_are_mains_bytes(switch):
    _extraction_prompt_pins(switch)


async def test_the_classifier_prompt_is_mains_bytes(monkeypatch):
    await _classifier_prompt_pins(monkeypatch, False)
