"""F027 under exact-day dates (W): a destructive cluster merge never folds dated rows.

The judge here always says merge. Dated moves, a visit and a move on the same day, and one dated move beside
stable facts keep their rows; the undated rest is merged alone only when it still makes a cluster. A skip
holds while the cluster's fingerprint (members, texts, dates) holds. With the switch off, F027 is main's.
"""

from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from nous.handlers.sleep_handler import _SLEEP_VERDICT_MAX_TOKENS, SleepHandler
from nous.storage.models import Event, Fact

W = {"temporal_extraction_enabled": True, "temporal_intervals_enabled": True}
EXACT = {**W, "temporal_exact_day_dates_enabled": True}
MAIN = {**W, "temporal_exact_day_dates_enabled": False}
MERGE = {"should_merge": True, "merged_content": "The user's moves and details, merged.", "confidence": 0.9}
QUITO, BOGOTA, LIMA = date(2026, 1, 10), date(2026, 3, 1), date(2026, 5, 1)
STABLE = ("The user's staff are two engineers.", "The user's phone is a Pixel.", "The user's desk faces east.")


@pytest.fixture
async def f027(heart, monkeypatch):
    agent = f"test-f027-mixed-{uuid4()}"
    saved = heart.agent_id, heart.facts.agent_id
    heart.agent_id = heart.facts.agent_id = agent
    subject = f"user life {uuid4().hex[:8]}"
    judge = AsyncMock(return_value=MERGE)
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", judge)

    async def emit_event(event_type, data):
        async with heart.db.session() as s:
            s.add(Event(agent_id=agent, event_type=event_type, data=data))
            await s.commit()

    def configure(flags: dict) -> SleepHandler:
        settings = heart.facts._settings.model_copy(
            update={
                **flags,
                "cluster_consolidation_min_facts": 3,
                "cluster_consolidation_max_facts": 10,
                "contradiction_recheck_cooldown_days": 30,
            }
        )
        heart.facts._settings = settings
        monkeypatch.setattr(heart, "settings", settings)
        return SleepHandler(SimpleNamespace(emit_event=emit_event), heart, settings, MagicMock(), llm_client=object())

    async def add(content: str, **dates) -> Fact:
        async with heart.db.session() as s:
            row = Fact(id=uuid4(), agent_id=agent, subject=subject, content=content, active=True, **dates)
            s.add(row)
            await s.commit()
            return row

    async def cycle(handler: SleepHandler) -> None:
        assert await handler._phase_cluster_consolidation({}) is True
        await asyncio.gather(*list(handler._pending_emits))

    async def rows(ids) -> list[Fact]:
        async with heart.db.session() as s:
            return [await s.get(Fact, i) for i in ids]

    async def update(fact_id, **cols) -> None:
        async with heart.db.session() as s:
            row = await s.get(Fact, fact_id)
            for k, v in cols.items():
                setattr(row, k, v)
            await s.commit()

    async def skips() -> int:
        async with heart.db.session() as s:
            q = select(func.count()).where(Event.agent_id == agent, Event.data["outcome"].astext == "mixed_periods")
            return (await s.execute(q)).scalar_one()

    saved_settings = heart.facts._settings
    try:
        yield SimpleNamespace(
            configure=configure,
            add=add,
            cycle=cycle,
            rows=rows,
            update=update,
            skips=skips,
            judge=judge,
            embed=heart._embeddings.embed,
        )
    finally:
        heart.facts._settings = saved_settings
        heart.agent_id, heart.facts.agent_id = saved
        async with heart.db.session() as s:
            for table in ("heart.facts", "brain.graph_edges", "nous_system.events"):
                await s.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": agent})
            await s.commit()


async def _moves(t) -> list[Fact]:
    return [
        await t.add("The user moved to Quito.", valid_from=QUITO),
        await t.add("The user moved to Bogota.", valid_from=BOGOTA),
        await t.add("The user moved to Lima.", valid_from=LIMA),
    ]


async def _ends(t) -> list[Fact]:
    return [await t.add("The user lived in Quito.", valid_from=QUITO, valid_to=end) for end in (BOGOTA, LIMA, None)]


@pytest.mark.postgres_only
@pytest.mark.parametrize("shape", [_moves, _ends], ids=["different_starts", "different_ends"])
async def test_dated_rows_with_different_intervals_are_never_merged(f027, shape):
    """Skipped as mixed_periods before the judge; the phase succeeds and no inheritance runs across intervals."""
    handler = f027.configure(EXACT)
    ids = [f.id for f in await shape(f027)]
    await f027.cycle(handler)
    assert f027.judge.await_count == 0
    assert all(r.active and r.superseded_by is None for r in await f027.rows(ids))
    assert await f027.skips() == 1


@pytest.mark.postgres_only
async def test_a_visit_and_a_move_on_the_same_day_are_never_merged(f027):
    handler = f027.configure(EXACT)
    day = date(2026, 2, 14)
    ids = [
        (await f027.add("The user visited Lima.", valid_from=day, valid_to=day, event_date=day)).id,
        (await f027.add("The user moved to Lima.", valid_from=day)).id,
        (await f027.add(STABLE[0])).id,
    ]
    await f027.cycle(handler)
    assert f027.judge.await_count == 0
    assert all(r.active and r.superseded_by is None for r in await f027.rows(ids))


@pytest.mark.postgres_only
@pytest.mark.parametrize("stable", [2, 3], ids=["below_threshold", "meets_threshold"])
async def test_one_dated_move_beside_stable_facts(f027, stable):
    """The stable facts are merged alone only when they still make a cluster; the move is never touched."""
    handler = f027.configure(EXACT)
    move = await f027.add("The user moved to Lima.", valid_from=LIMA)
    others = [(await f027.add(c)).id for c in STABLE[:stable]]
    await f027.cycle(handler)
    (row,) = await f027.rows([move.id])
    assert row.active and row.superseded_by is None and (row.valid_from, row.valid_to) == (LIMA, None)
    merged = stable >= 3
    assert f027.judge.await_count == int(merged)
    if merged:
        shown = f027.judge.call_args.kwargs["user_message"]
        assert "moved to Lima" not in shown and all(c in shown for c in STABLE)
    assert [r.active for r in await f027.rows(others)] == [not merged] * stable
    assert await f027.skips() == int(not merged)


@pytest.mark.postgres_only
async def test_a_partial_merge_counts_its_sources_apart_from_the_cluster(f027, monkeypatch):
    """Three merged plus two protected: cluster_count and source_count (the cooldown key) are 5, the sources 3,
    and the audit shows the judge 3 sources, no truncation note."""
    from nous_eval.probes import sleep_action_audit as audit

    handler = f027.configure(EXACT)
    await f027.add("The user moved to Lima.", valid_from=LIMA)
    await f027.add("The user moved to Quito.", valid_from=QUITO)
    for c in STABLE:
        await f027.add(c)
    await f027.cycle(handler)
    assert f027.judge.await_count == 1
    assert "moved to" not in f027.judge.call_args.kwargs["user_message"]
    async with handler._heart.db.session() as s:
        q = select(Event.data).where(Event.agent_id == handler._heart.agent_id)
        (data,) = (await s.execute(q.where(Event.event_type == "f027_cluster_merge"))).scalars().all()
    assert data["outcome"] == "merged"
    assert (data["cluster_count"], data["source_count"]) == (5, 5)
    assert (len(data["source_fact_ids"]), len(data["protected_fact_ids"])) == (3, 2)

    prompts: list[str] = []

    async def judge_one(_client, _model, prompt, _limiter):
        prompts.append(prompt)
        return {"verdict": "correct", "reason": ""}

    monkeypatch.setattr(audit, "fetch_recent_actions", AsyncMock(return_value=[{"data": data}]))
    monkeypatch.setattr(audit, "fetch_fact_content", AsyncMock(return_value="a source fact"))
    monkeypatch.setattr(audit, "_judge_one", judge_one)
    (judged,) = await audit.audit_f027(None, None, None, "m", None, "agent", 7, 10)
    assert judged.action_summary.endswith("(3 facts)")
    assert "Source facts (3):" in prompts[0] and prompts[0].count("- a source fact") == 3
    assert "NOTE: showing" not in prompts[0]


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    "temporal",
    ["The user stayed in Lima in February 2026.", "The user has lived in Quito since 2024."],
    ids=["undated_stay", "undated_state"],
)
async def test_a_period_named_only_in_the_text_is_protected_like_a_date(f027, temporal):
    """Replay shape: staff and phone beside an undated stay. The pair alone is below the threshold."""
    handler = f027.configure(EXACT)
    ids = [(await f027.add(temporal)).id] + [(await f027.add(c)).id for c in STABLE[:2]]
    await f027.cycle(handler)
    assert f027.judge.await_count == 0
    assert all(r.active and r.superseded_by is None for r in await f027.rows(ids))
    assert await f027.skips() == 1


@pytest.mark.postgres_only
async def test_a_summary_that_restates_the_move_neither_confirms_nor_replaces_it(f027):
    handler = f027.configure(EXACT)
    said = "The user moved to Lima, Peru, for a new job."
    move = await f027.add(said, valid_from=LIMA, embedding=await f027.embed(said))
    others = [(await f027.add(c)).id for c in STABLE]
    f027.judge.return_value = {**MERGE, "merged_content": said}
    await f027.cycle(handler)
    (row,) = await f027.rows([move.id])
    assert row.active and row.superseded_by is None and row.confirmation_count == 0
    assert [r.active for r in await f027.rows(others)] == [False] * 3


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["date", "member"])
async def test_a_skip_holds_until_a_date_or_a_member_changes(f027, change):
    handler = f027.configure(EXACT)
    moves = await _moves(f027)
    await f027.cycle(handler)
    await f027.cycle(handler)
    assert await f027.skips() == 1  # unchanged: the skip holds
    if change == "date":
        await f027.update(moves[1].id, valid_from=date(2026, 3, 2))  # a corrected date, same count
    else:
        await f027.update(moves[1].id, active=False)  # replaced at the same count
        await f027.add("The user moved to Cusco.", valid_from=BOGOTA)
    await f027.cycle(handler)
    assert await f027.skips() == 2  # checked again
    assert f027.judge.await_count == 0


@pytest.mark.postgres_only
async def test_a_skip_recorded_under_the_switch_is_ignored_after_a_rollback(f027):
    await _moves(f027)
    await f027.cycle(f027.configure(EXACT))
    assert (await f027.skips(), f027.judge.await_count) == (1, 0)
    await f027.cycle(f027.configure(MAIN))
    assert f027.judge.await_count == 1  # main's F027 judges the cluster, as if the switch had never been on


@pytest.mark.postgres_only
async def test_with_the_switch_off_f027_merges_the_dated_moves_as_main_does(f027):
    handler = f027.configure(MAIN)
    ids = [f.id for f in await _moves(f027)]
    await f027.cycle(handler)
    assert f027.judge.await_count == 1
    # The merge verdict gets the sleep verdict budget (thinking spends the same budget on Sonnet 5.5).
    assert f027.judge.call_args.kwargs["purpose"] == "sleep_merge"
    assert f027.judge.call_args.kwargs["max_tokens"] == _SLEEP_VERDICT_MAX_TOKENS == 4000
    assert [r.active for r in await f027.rows(ids)] == [False] * 3
    assert await f027.skips() == 0
