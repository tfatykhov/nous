"""Bi-temporal facts, PR2: supersession on time, flag S (``temporal_supersession_enabled``).

A judged conflict (classifier UPDATE or CONTRADICTION at confidence >= 0.8) is
still required. The intervals then decide only coexistence and direction:

- disjoint intervals coexist (for points this is the F075 rule), before any
  classifier call;
- the later-starting fact wins, and the loser's open interval is closed the day
  before the winner starts;
- a late-arriving fact that started earlier is closed the day before the stored
  one starts, and both stay active;
- a NULL date is never compared: today's logic runs, ordered by statement time.

With S off every path is unchanged.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from nous.config import Settings
from nous.heart.facts import FactManager
from nous.heart.schemas import FactInput
from nous.storage.models import Fact

UPDATE_NEW = {"relation": "UPDATE", "current_fact": "new", "confidence": 0.9}
CONTRADICTION = {"relation": "CONTRADICTION", "current_fact": "new", "confidence": 0.9}
UNRELATED = {"relation": "UNRELATED", "current_fact": "", "confidence": 0.9}
WEAK_UPDATE = {"relation": "UPDATE", "current_fact": "new", "confidence": 0.7}

BERLIN = "Tim has lived in Berlin, in the Mitte district, since June 2024."
PARIS = "Tim has lived in Paris, near the Canal Saint-Martin, since January 2024."
JAN, MAY_31, JUN = date(2024, 1, 1), date(2024, 5, 31), date(2024, 6, 1)


def _flags(heart, *, s: bool, r2: bool = True, **extra) -> None:
    heart.facts._settings = heart.facts._settings.model_copy(
        update={"supersession_key_resolution_enabled": r2, "temporal_supersession_enabled": s, **extra}
    )


def _classifier(monkeypatch, heart, verdict: dict) -> AsyncMock:
    mock = AsyncMock(return_value=verdict)
    monkeypatch.setattr(heart.facts, "_classify_fact_pair", mock)
    monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: True)
    return mock


async def _row(session, fact_id) -> Fact:
    row = await session.get(Fact, fact_id)
    await session.refresh(row)
    return row


async def _keyed(heart, session, content: str, slot: str = "residence", **kw):
    detail = await heart.learn(
        FactInput(content=content, subject_key="tim", attribute_key=slot, source="user_stated", **kw),
        session=session,
    )
    return detail.id


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_s_defaults_off():
    assert Settings.model_fields["temporal_supersession_enabled"].default is False


# ---------------------------------------------------------------------------
# Statement-time tie-break (pure)
# ---------------------------------------------------------------------------


def _manager(s: bool) -> FactManager:
    fm = FactManager.__new__(FactManager)
    fm._settings = SimpleNamespace(temporal_supersession_enabled=s)
    return fm


def _f(learned: datetime, mentioned: datetime | None = None) -> SimpleNamespace:
    return SimpleNamespace(source_ordinal=None, source_episode_id=None, learned_at=learned, mentioned_at=mentioned)


T = datetime(2026, 11, 1, tzinfo=UTC)


def test_contradiction_order_is_statement_time_under_s():
    # Ingested in the opposite order to when they were said (a backfill).
    old = _f(T, mentioned=datetime(2024, 6, 1, tzinfo=UTC))
    new = _f(datetime(2026, 10, 1, tzinfo=UTC), mentioned=datetime(2024, 7, 1, tzinfo=UTC))
    assert _manager(False)._pick_contradiction_winner(old, new) is old  # later learned_at
    assert _manager(True)._pick_contradiction_winner(old, new) is new  # later statement


def test_equal_statement_times_fall_back_to_learned_at():
    """Facts from one episode share its start: statement time ties, learned_at decides."""
    said = datetime(2024, 6, 1, tzinfo=UTC)
    old, new = _f(datetime(2026, 10, 1, tzinfo=UTC), said), _f(T, said)
    assert _manager(True)._pick_contradiction_winner(old, new) is new
    assert _manager(True)._pick_contradiction_winner(_f(T, said), _f(T, said)) is None


def test_a_missing_statement_time_reads_as_learned_at():
    old = _f(T, mentioned=None)  # learn_fact: said when learned
    new = _f(datetime(2026, 12, 1, tzinfo=UTC), mentioned=datetime(2024, 1, 1, tzinfo=UTC))
    assert _manager(True)._pick_contradiction_winner(old, new) is old
    assert _manager(False)._pick_contradiction_winner(old, new) is new


def test_update_recency_is_statement_time_under_s():
    old = _f(T, mentioned=datetime(2024, 6, 1, tzinfo=UTC))
    new = _f(datetime(2026, 10, 1, tzinfo=UTC), mentioned=datetime(2024, 7, 1, tzinfo=UTC))
    assert _manager(False)._pick_winner(new, old, {}) == (old, new)
    assert _manager(True)._pick_winner(new, old, {}) == (new, old)


# ---------------------------------------------------------------------------
# apply_supersession closes the loser's open interval
# ---------------------------------------------------------------------------


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("s", "loser_to", "winner_from", "expected_to"),
    [
        (True, None, JUN, MAY_31),
        (False, None, JUN, None),
        (True, date(2024, 3, 31), JUN, date(2024, 3, 31)),  # already closed: unchanged
        (True, None, date(2023, 12, 1), None),  # the winner started first: nothing to close
        (True, None, None, None),  # an unknown start is never compared
    ],
)
async def test_apply_supersession_closes_the_losers_open_interval(
    heart, session, s, loser_to, winner_from, expected_to
):
    _flags(heart, s=s, r2=False)
    loser = await heart.learn(
        FactInput(content=f"{PARIS} ({uuid4()})", valid_from=JAN, valid_to=loser_to, source="user_stated"),
        session=session,
    )
    winner = await heart.learn(
        FactInput(content=f"{BERLIN} ({uuid4()})", valid_from=winner_from, source="user_stated"),
        session=session,
    )
    assert await heart.facts.apply_supersession(winner.id, loser.id, session) is True
    row = await _row(session, loser.id)
    assert row.active is False and row.superseded_by == winner.id
    assert row.valid_to == expected_to


# ---------------------------------------------------------------------------
# Keyed write path (R2)
# ---------------------------------------------------------------------------


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [True, False])
async def test_keyed_points_on_different_days_coexist_without_a_classifier_call(heart, session, monkeypatch, s):
    _flags(heart, s=s)
    cls = _classifier(monkeypatch, heart, CONTRADICTION)
    a = await _keyed(
        heart,
        session,
        "The quarterly review with the board took place on 10 March 2024.",
        "review",
        event_date="2024-03-10",
    )
    b = await _keyed(
        heart,
        session,
        "The quarterly review with the board took place on 12 March 2024.",
        "review",
        event_date="2024-03-12",
    )
    assert cls.await_count == 0
    assert (await _row(session, a)).active and (await _row(session, b)).active


@pytest.mark.postgres_only
async def test_keyed_late_arrival_closes_the_new_fact_and_keeps_both(heart, session, monkeypatch):
    _flags(heart, s=True)
    _classifier(monkeypatch, heart, UPDATE_NEW)
    berlin = await _keyed(heart, session, BERLIN, valid_from=JUN)
    paris = await _keyed(heart, session, PARIS, valid_from=JAN)  # arrives later, started earlier
    b, p = await _row(session, berlin), await _row(session, paris)
    assert b.active and b.superseded_by is None and b.valid_to is None
    assert p.active and p.superseded_by is None
    assert (p.valid_from, p.valid_to) == (JAN, MAY_31)


@pytest.mark.postgres_only
async def test_keyed_late_arrival_with_s_off_supersedes_as_before(heart, session, monkeypatch):
    _flags(heart, s=False)
    _classifier(monkeypatch, heart, UPDATE_NEW)
    berlin = await _keyed(heart, session, BERLIN, valid_from=JUN)
    paris = await _keyed(heart, session, PARIS, valid_from=JAN)
    b, p = await _row(session, berlin), await _row(session, paris)
    assert b.active is False and b.superseded_by == paris
    assert p.active and p.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("verdict", [UPDATE_NEW, CONTRADICTION], ids=["update", "contradiction"])
async def test_keyed_forward_update_supersedes_and_closes_the_old_state(heart, session, monkeypatch, verdict):
    _flags(heart, s=True)
    _classifier(monkeypatch, heart, verdict)
    paris = await _keyed(heart, session, PARIS, valid_from=JAN)
    berlin = await _keyed(heart, session, BERLIN, valid_from=JUN)
    p, b = await _row(session, paris), await _row(session, berlin)
    assert p.active is False and p.superseded_by == berlin
    assert (p.valid_from, p.valid_to) == (JAN, MAY_31)
    assert b.active and b.valid_to is None


@pytest.mark.postgres_only
async def test_keyed_forward_update_with_s_off_leaves_the_interval_open(heart, session, monkeypatch):
    _flags(heart, s=False)
    _classifier(monkeypatch, heart, UPDATE_NEW)
    paris = await _keyed(heart, session, PARIS, valid_from=JAN)
    berlin = await _keyed(heart, session, BERLIN, valid_from=JUN)
    p = await _row(session, paris)
    assert p.active is False and p.superseded_by == berlin and p.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("verdict", [UNRELATED, WEAK_UPDATE], ids=["unrelated", "low_confidence"])
async def test_keyed_intervals_never_act_without_a_judged_conflict(heart, session, monkeypatch, verdict):
    _flags(heart, s=True)
    _classifier(monkeypatch, heart, verdict)
    berlin = await _keyed(heart, session, BERLIN, valid_from=JUN)
    paris = await _keyed(heart, session, PARIS, valid_from=JAN)
    b, p = await _row(session, berlin), await _row(session, paris)
    assert b.active and p.active
    assert b.valid_to is None and p.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [True, False])
async def test_keyed_undated_facts_resolve_as_with_s_off(heart, session, monkeypatch, s):
    """NULL intervals and NULL statement times: S changes nothing."""
    _flags(heart, s=s)
    _classifier(monkeypatch, heart, UPDATE_NEW)
    old = await _keyed(heart, session, "The production database runs on Postgres sixteen point four.", "db")
    new = await _keyed(heart, session, "The production database runs on Postgres seventeen point one.", "db")
    o, n = await _row(session, old), await _row(session, new)
    assert o.active is False and o.superseded_by == new and o.valid_to is None
    assert n.active


@pytest.mark.postgres_only
@pytest.mark.parametrize(("verdict", "superseded"), [(UNRELATED, False), (CONTRADICTION, True)])
async def test_keyed_a_trip_inside_a_residence_is_protected_only_by_the_classifier(
    heart, session, monkeypatch, verdict, superseded
):
    _flags(heart, s=True)
    _classifier(monkeypatch, heart, verdict)
    home = await _keyed(heart, session, PARIS, "whereabouts", valid_from=JAN)
    trip = await _keyed(
        heart,
        session,
        "Tim was on a work trip to Rome from 3 to 10 March 2024.",
        "whereabouts",
        valid_from="2024-03-03",
        valid_to="2024-03-10",
    )
    h = await _row(session, home)
    assert (h.active is False) is superseded
    assert h.valid_to == (date(2024, 3, 2) if superseded else None)
    assert (await _row(session, trip)).active


MUNICH = "Tim moved to Munich, to an apartment in Schwabing, on 1 June 2024."
BERLIN_MOVE = "Tim moved to Berlin, to an apartment in Mitte, on 1 June 2024."


@pytest.mark.postgres_only
async def test_keyed_tie_on_update_keeps_todays_direction_and_never_closes(heart, session, monkeypatch):
    """Same start: the intervals decide nothing. The classifier's direction stands,
    and a start that is not strictly later never closes the loser."""
    _flags(heart, s=True)
    _classifier(monkeypatch, heart, UPDATE_NEW)
    old = await _keyed(heart, session, BERLIN_MOVE, valid_from=JUN)
    new = await _keyed(heart, session, MUNICH, valid_from=JUN)
    o = await _row(session, old)
    assert o.active is False and o.superseded_by == new
    assert o.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("new_said_later", [True, False])
async def test_keyed_tie_on_contradiction_resolves_by_statement_time(heart, session, monkeypatch, new_said_later):
    _flags(heart, s=True)
    _classifier(monkeypatch, heart, CONTRADICTION)
    early, late = datetime(2024, 6, 2, tzinfo=UTC), datetime(2024, 6, 9, tzinfo=UTC)
    old = await _keyed(heart, session, BERLIN_MOVE, valid_from=JUN, mentioned_at=early if new_said_later else late)
    new = await _keyed(heart, session, MUNICH, valid_from=JUN, mentioned_at=late if new_said_later else early)
    o, n = await _row(session, old), await _row(session, new)
    loser, winner = (o, n) if new_said_later else (n, o)
    assert loser.active is False and loser.superseded_by == winner.id
    assert winner.active and loser.valid_to is None


# ---------------------------------------------------------------------------
# Legacy same-subject write path (R2 off)
# ---------------------------------------------------------------------------


def _vec(sim_to_base: float) -> list[float]:
    v = [0.0] * 1536
    v[1500] = sim_to_base
    v[1501] = math.sqrt(max(0.0, 1.0 - sim_to_base**2))
    return v


async def _subject(heart, session, content: str, subject: str, sim: float, **kw):
    detail = await heart.learn(
        FactInput(content=content, subject=subject, source="user_stated", **kw),
        session=session,
        precomputed_embedding=_vec(sim),
    )
    return detail.id


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [True, False])
async def test_legacy_late_arrival_in_the_judged_band(heart, session, monkeypatch, s):
    _flags(heart, s=s, r2=False)
    monkeypatch.setattr(heart.facts, "_llm", object())
    _classifier(monkeypatch, heart, UPDATE_NEW)
    subject = f"Tim residence {uuid4().hex[:8]}"
    berlin = await _subject(heart, session, BERLIN, subject, 1.0, valid_from=JUN)
    paris = await _subject(heart, session, PARIS, subject, 0.83, valid_from=JAN)
    b, p = await _row(session, berlin), await _row(session, paris)
    if s:
        assert b.active and p.active and b.superseded_by is None
        assert p.valid_to == MAY_31
    else:
        assert b.active is False and b.superseded_by == paris and p.valid_to is None


@pytest.mark.postgres_only
async def test_legacy_forward_update_in_the_judged_band(heart, session, monkeypatch):
    _flags(heart, s=True, r2=False)
    monkeypatch.setattr(heart.facts, "_llm", object())
    _classifier(monkeypatch, heart, CONTRADICTION)
    subject = f"Tim residence {uuid4().hex[:8]}"
    paris = await _subject(heart, session, PARIS, subject, 1.0, valid_from=JAN)
    berlin = await _subject(heart, session, BERLIN, subject, 0.83, valid_from=JUN)
    p = await _row(session, paris)
    assert p.active is False and p.superseded_by == berlin and p.valid_to == MAY_31


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [True, False])
async def test_legacy_unjudged_near_duplicate_keeps_its_direction(heart, session, monkeypatch, s):
    """Above 0.95 no classifier runs: the new fact supersedes as before. Under S the
    deactivation goes through apply_supersession, so the old state is closed."""
    _flags(heart, s=s, r2=False, fact_native_cosine_threshold=0.99)
    cls = _classifier(monkeypatch, heart, CONTRADICTION)
    subject = f"Tim residence {uuid4().hex[:8]}"
    old = await _subject(heart, session, "Tim lives in Paris, since January 2024.", subject, 1.0, valid_from=JAN)
    new = await _subject(heart, session, "Tim lives in Paris, since June 2024.", subject, 0.97, valid_from=JUN)
    assert cls.await_count == 0
    o = await _row(session, old)
    assert o.active is False and o.superseded_by == new
    assert o.valid_to == (MAY_31 if s else None)


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [True, False])
async def test_legacy_disjoint_states_coexist_before_the_classifier(heart, session, monkeypatch, s):
    _flags(heart, s=s, r2=False)
    monkeypatch.setattr(heart.facts, "_llm", object())
    cls = _classifier(monkeypatch, heart, UPDATE_NEW)
    subject = f"Tim residence {uuid4().hex[:8]}"
    old = await _subject(
        heart,
        session,
        "Tim lived in Lyon from January to March 2023.",
        subject,
        1.0,
        valid_from="2023-01-01",
        valid_to="2023-03-31",
    )
    await _subject(heart, session, BERLIN, subject, 0.83, valid_from=JUN)
    # With S on the pair is disjoint and never judged; with S off the classifier decides.
    assert (cls.await_count == 0) is s
    assert (await _row(session, old)).active is s


# ---------------------------------------------------------------------------
# Sleep sweep (find_key_conflict_pairs + resolve_key_conflict_pair)
# ---------------------------------------------------------------------------


@pytest.fixture
async def own_agent(heart):
    agent = f"test-t2-sweep-{uuid4()}"
    saved = heart.facts.agent_id
    heart.facts.agent_id = agent
    try:
        yield agent
    finally:
        heart.facts.agent_id = saved
        async with heart.db.session() as s:
            await s.execute(text("DELETE FROM heart.facts WHERE agent_id = :a"), {"a": agent})
            await s.execute(text("DELETE FROM brain.graph_edges WHERE agent_id = :a"), {"a": agent})
            await s.execute(text("DELETE FROM nous_system.events WHERE agent_id = :a"), {"a": agent})
            await s.commit()


async def _stored(heart, agent: str, content: str, learned: datetime, **cols) -> Fact:
    async with heart.db.session() as s:
        row = Fact(
            id=uuid4(),
            agent_id=agent,
            content=content,
            subject_key="tim",
            attribute_key="residence",
            learned_at=learned,
            active=True,
            **cols,
        )
        s.add(row)
        await s.commit()
        return row


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [True, False])
async def test_the_sweep_skips_coexisting_pairs_only_under_s(heart, own_agent, s):
    _flags(heart, s=s)
    lyon = await _stored(
        heart, own_agent, "Tim lived in Lyon in 2023.", T, valid_from=date(2023, 1, 1), valid_to=date(2023, 12, 31)
    )
    berlin = await _stored(heart, own_agent, BERLIN, datetime(2026, 11, 2, tzinfo=UTC), valid_from=JUN)
    pairs = {(p["id1"], p["id2"]) for p in await heart.facts.find_key_conflict_pairs(limit=10)}
    assert ((lyon.id, berlin.id) in pairs) is not s
    # The paged branch carries the same rule.
    after = (datetime(2000, 1, 1, tzinfo=UTC), uuid4(), datetime(2000, 1, 1, tzinfo=UTC), uuid4())
    paged = {(p["id1"], p["id2"]) for p in await heart.facts.find_key_conflict_pairs(limit=10, after=after)}
    assert ((lyon.id, berlin.id) in paged) is not s


@pytest.mark.postgres_only
async def test_the_sweep_closes_a_late_arrival_and_then_leaves_the_pair_alone(heart, own_agent, monkeypatch):
    _flags(heart, s=True)
    _classifier(monkeypatch, heart, UPDATE_NEW)
    berlin = await _stored(heart, own_agent, BERLIN, T, valid_from=JUN)
    paris = await _stored(heart, own_agent, PARIS, datetime(2026, 11, 2, tzinfo=UTC), valid_from=JAN)
    (pair,) = await heart.facts.find_key_conflict_pairs(limit=10)
    assert (pair["id1"], pair["id2"]) == (berlin.id, paris.id)
    assert await heart.facts.resolve_key_conflict_pair(pair["id1"], pair["id2"], pair["c1"], pair["c2"]) is False
    async with heart.db.session() as s:
        b, p = await s.get(Fact, berlin.id), await s.get(Fact, paris.id)
        assert b.active and p.active and b.superseded_by is None and p.superseded_by is None
        assert (p.valid_from, p.valid_to) == (JAN, MAY_31) and b.valid_to is None
    # Now disjoint: the next sweep does not pair them again.
    assert await heart.facts.find_key_conflict_pairs(limit=10) == []


@pytest.mark.postgres_only
async def test_the_sweep_forward_update_closes_the_loser(heart, own_agent, monkeypatch):
    _flags(heart, s=True)
    _classifier(monkeypatch, heart, CONTRADICTION)
    paris = await _stored(heart, own_agent, PARIS, T, valid_from=JAN)
    berlin = await _stored(heart, own_agent, BERLIN, datetime(2026, 11, 2, tzinfo=UTC), valid_from=JUN)
    assert await heart.facts.resolve_key_conflict_pair(paris.id, berlin.id, PARIS, BERLIN) is True
    async with heart.db.session() as s:
        p = await s.get(Fact, paris.id)
        assert p.active is False and p.superseded_by == berlin.id and p.valid_to == MAY_31


@pytest.mark.postgres_only
async def test_the_sweep_never_judges_a_pair_that_became_disjoint(heart, own_agent, monkeypatch):
    """A page can go stale: an earlier pair on it closed one side."""
    _flags(heart, s=True)
    cls = _classifier(monkeypatch, heart, UPDATE_NEW)
    lyon = await _stored(
        heart, own_agent, "Tim lived in Lyon in 2023.", T, valid_from=date(2023, 1, 1), valid_to=date(2023, 12, 31)
    )
    berlin = await _stored(heart, own_agent, BERLIN, datetime(2026, 11, 2, tzinfo=UTC), valid_from=JUN)
    assert await heart.facts.resolve_key_conflict_pair(lyon.id, berlin.id, lyon.content, BERLIN) is False
    assert cls.await_count == 0
    async with heart.db.session() as s:
        assert (await s.execute(select(Fact.active).where(Fact.id == lyon.id))).scalar_one() is True


# ---------------------------------------------------------------------------
# The post-insert contradiction scan in _learn
# ---------------------------------------------------------------------------


@pytest.mark.postgres_only
@pytest.mark.parametrize("path", ["legacy", "keyed"])
@pytest.mark.parametrize("verdict", [UPDATE_NEW, CONTRADICTION], ids=["update", "contradiction"])
async def test_the_contradiction_scan_leaves_a_coexisting_pair_alone(heart, session, monkeypatch, path, verdict):
    """Both resolvers skip a pair whose intervals share no day. The scan that runs
    after them (cosine 0.85-0.95) must skip it too: an UPDATE verdict there would
    deactivate the older fact, and a CONTRADICTION verdict would flag the pair."""
    _flags(heart, s=True, r2=(path == "keyed"))
    monkeypatch.setattr(heart.facts, "_llm", object())
    cls = _classifier(monkeypatch, heart, verdict)
    keys = {"subject_key": "tim", "attribute_key": "residence"} if path == "keyed" else {}
    subject = f"Tim residence {uuid4().hex[:8]}"

    async def learn(content: str, sim: float, **kw):
        detail = await heart.learn(
            FactInput(content=content, subject=subject, source="user_stated", **keys, **kw),
            session=session,
            precomputed_embedding=_vec(sim),
        )
        return detail

    lyon = await learn(
        "Tim lived in Lyon from January to March 2023.", 1.0, valid_from="2023-01-01", valid_to="2023-03-31"
    )
    berlin = await learn(BERLIN, 0.9, valid_from=JUN)
    assert berlin.contradiction_warning is None
    assert cls.await_count == 0
    lo, b = await _row(session, lyon.id), await _row(session, berlin.id)
    assert lo.active and lo.superseded_by is None and lo.contradiction_of is None
    assert b.active and b.contradiction_of is None
    assert lo.confidence == 1.0


# ---------------------------------------------------------------------------
# F031 sleep contradiction finder
# ---------------------------------------------------------------------------


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [True, False])
async def test_f031_leaves_a_closed_late_arrival_alone_across_sleep_cycles(heart, own_agent, monkeypatch, s):
    """A late arrival S closed stays active beside the stored fact, same subject
    and similar text. F031 must not judge the pair every cycle: each call spends
    budget, and a SUPERSEDE or MERGE verdict would undo the coexistence."""
    from nous.handlers.sleep_handler import SleepHandler

    _flags(heart, s=s)
    saved_heart_agent = heart.agent_id
    heart.agent_id = own_agent
    subject = "Tim residence"
    berlin = await _stored(heart, own_agent, BERLIN, T, valid_from=JUN, subject=subject, embedding=_vec(1.0))
    paris = await _stored(
        heart,
        own_agent,
        PARIS,
        datetime(2026, 11, 2, tzinfo=UTC),
        valid_from=JAN,
        valid_to=MAY_31,
        subject=subject,
        embedding=_vec(0.85),
    )
    llm = AsyncMock(return_value={"action": "SUPERSEDE_A", "confidence": 0.95, "reason": "B is later"})
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", llm)
    handler = SleepHandler(AsyncMock(), heart, heart.facts._settings, AsyncMock(), llm_client=object())
    try:
        for _ in range(2):
            assert await handler._phase_resolve_contradictions({}) is True
            if not s:
                break  # with S off the pair is judged, as before
        async with heart.db.session() as session:
            rows = {r.id: r for r in (await session.execute(select(Fact).where(Fact.agent_id == own_agent))).scalars()}
        if s:
            assert llm.await_count == 0
            assert rows[berlin.id].active and rows[paris.id].active
        else:
            assert llm.await_count == 1
    finally:
        heart.agent_id = saved_heart_agent
        async with heart.db.session() as session:
            await session.execute(text("DELETE FROM nous_system.events WHERE agent_id = :a"), {"a": own_agent})
            await session.commit()


# ---------------------------------------------------------------------------
# W (#1067): undated stays in different months share a subject, never a conflict
# ---------------------------------------------------------------------------

FEB_TRIP = "The user stayed in Lima in February 2026."
MAY_TRIP = "The user stayed in Lima again in May 2026."
EXACT = {
    "temporal_extraction_enabled": True,
    "temporal_intervals_enabled": True,
    "temporal_exact_day_dates_enabled": True,
}
MAIN = {**EXACT, "temporal_exact_day_dates_enabled": False}  # W on, switch off


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("sim", [0.98, 0.9], ids=["above_dedup", "judged_band"])
@pytest.mark.parametrize("feb_first", [True, False], ids=["feb_first", "may_first"])
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
async def test_two_stays_in_different_months_stay_active_after_write_and_sweep(
    heart, own_agent, monkeypatch, keys, feb_first, sim, s
):
    _flags(heart, s=s, r2=keys, **EXACT)
    monkeypatch.setattr(heart.facts, "_llm", object())
    cls = _classifier(monkeypatch, heart, UPDATE_NEW)  # would supersede if the pair were ever judged
    slot = {"subject_key": "lima", "attribute_key": "trip"} if keys else {}
    ids = []
    for content, vec in zip((FEB_TRIP, MAY_TRIP) if feb_first else (MAY_TRIP, FEB_TRIP), (1.0, sim), strict=True):
        detail = await heart.learn(
            FactInput(content=content, subject="Lima trips", source="user_stated", **slot),
            precomputed_embedding=_vec(vec),
        )
        ids.append(detail.id)

    async def active() -> set:
        async with heart.db.session() as sess:
            rows = await sess.execute(
                select(Fact.id).where(Fact.id.in_(ids), Fact.active == True, Fact.superseded_by.is_(None))  # noqa: E712
            )
            return set(rows.scalars())

    assert await active() == set(ids)
    pairs = await heart.facts.find_key_conflict_pairs(limit=10)
    assert bool(pairs) is keys  # the sweep still sees the keyed pair, and leaves it alone
    for p in pairs:
        assert await heart.facts.resolve_key_conflict_pair(p["id1"], p["id2"], p["c1"], p["c2"]) is False
    assert await active() == set(ids)
    assert cls.await_count == 0


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
@pytest.mark.parametrize(
    ("later", "judged"),
    [(MAY_TRIP, False), ("The user stayed in Lima in 2026.", True)],
    ids=["different_month", "same_year_judged"],
)
async def test_the_sweep_leaves_a_stored_pair_of_different_months_alone_under_w(
    heart, own_agent, monkeypatch, later, judged, switch
):
    """A pair written before W's text rule reappears in the sweep: it is not judged; a pair without proof still is.
    With the switch off every pair is judged, as on main."""
    judged = judged or not switch
    _flags(heart, s=False, **(EXACT if switch else MAIN))
    cls = _classifier(monkeypatch, heart, UPDATE_NEW)
    feb = await _stored(heart, own_agent, FEB_TRIP, T)
    new = await _stored(heart, own_agent, later, datetime(2026, 11, 2, tzinfo=UTC))
    await heart.facts.resolve_key_conflict_pair(feb.id, new.id, FEB_TRIP, later)
    assert (cls.await_count > 0) is judged
    async with heart.db.session() as sess:
        assert (await sess.get(Fact, feb.id)).active is not judged


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("action", ["SUPERSEDE_A", "SUPERSEDE_B", "MERGE", "REMOVE_A", "REMOVE_B"])
async def test_f031_never_judges_two_stays_in_different_months(heart, own_agent, monkeypatch, action, s):
    """Recheck #1067: at cosine 0.90 the pair reached F031, and a SUPERSEDE verdict left one row."""
    from nous.handlers.sleep_handler import SleepHandler

    _flags(heart, s=s, **EXACT)
    saved_heart_agent = heart.agent_id
    heart.agent_id = own_agent
    feb = await _stored(heart, own_agent, FEB_TRIP, T, subject="Lima trips", embedding=_vec(1.0))
    may = await _stored(
        heart, own_agent, MAY_TRIP, datetime(2026, 11, 2, tzinfo=UTC), subject="Lima trips", embedding=_vec(0.9)
    )
    verdict = {"action": action, "confidence": 0.99, "reason": "stub", "merged_content": "Lima stays."}
    llm = AsyncMock(return_value=verdict)
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", llm)
    handler = SleepHandler(AsyncMock(), heart, heart.facts._settings, AsyncMock(), llm_client=object())
    try:
        assert await heart.facts.find_contradiction_candidates(limit=10) == []
        assert await handler._phase_resolve_contradictions({}) is True
        assert llm.await_count == 0
        async with heart.db.session() as sess:
            rows = [await sess.get(Fact, i) for i in (feb.id, may.id)]
            assert all(r.active and r.superseded_by is None for r in rows)
        # An intentional correction still applies: the guard sits before judgment, not in the primitive.
        async with heart.db.session() as sess:
            assert await heart.facts.apply_supersession(may.id, feb.id, sess) is True
            await sess.commit()
        async with heart.db.session() as sess:
            assert (await sess.get(Fact, feb.id)).active is False
    finally:
        heart.agent_id = saved_heart_agent


@pytest.mark.postgres_only
async def test_with_the_switch_off_a_sleep_pass_judges_the_two_stays_as_main_does(heart, own_agent, monkeypatch):
    from nous.handlers.sleep_handler import SleepHandler

    _flags(heart, s=False, **MAIN)
    saved_heart_agent = heart.agent_id
    heart.agent_id = own_agent
    feb = await _stored(heart, own_agent, FEB_TRIP, T, subject="Lima trips", embedding=_vec(1.0))
    may = await _stored(
        heart, own_agent, MAY_TRIP, datetime(2026, 11, 2, tzinfo=UTC), subject="Lima trips", embedding=_vec(0.9)
    )
    llm = AsyncMock(return_value={"action": "SUPERSEDE_B", "confidence": 0.99, "reason": "stub"})
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", llm)
    handler = SleepHandler(AsyncMock(), heart, heart.facts._settings, AsyncMock(), llm_client=object())
    try:
        assert len(await heart.facts.find_contradiction_candidates(limit=10)) == 1
        assert await handler._phase_resolve_contradictions({}) is True
        assert llm.await_count == 1
        async with heart.db.session() as sess:
            assert sorted([(await sess.get(Fact, i)).active for i in (feb.id, may.id)]) == [False, True]
    finally:
        heart.agent_id = saved_heart_agent


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_f031_refills_the_slot_a_different_period_pair_held(heart, own_agent, switch):
    _flags(heart, s=False, **(EXACT if switch else MAIN))
    feb = await _stored(heart, own_agent, FEB_TRIP, T, subject="Lima trips", embedding=_vec(1.0))
    may = await _stored(heart, own_agent, MAY_TRIP, T, subject="Lima trips", embedding=_vec(0.94))
    a = await _stored(heart, own_agent, PARIS, T, subject="Tim home", embedding=_vec(1.0))
    b = await _stored(heart, own_agent, BERLIN, T, subject="Tim home", embedding=_vec(0.85))
    (pair,) = await heart.facts.find_contradiction_candidates(limit=1)
    # Switch off: main's one query, the nearest pair first.
    assert {pair["fact1_id"], pair["fact2_id"]} == ({a.id, b.id} if switch else {feb.id, may.id})


JAN_17 = date(2026, 1, 17)


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
async def test_f031_reads_the_end_of_a_dated_point(heart, own_agent, s):
    """Recheck #1067: a Jan 17 point read as open-ended covered the undated February stay."""
    _flags(heart, s=s, **EXACT)
    point = {"valid_from": JAN_17, "valid_to": JAN_17, "event_date": JAN_17}
    await _stored(heart, own_agent, "The user visited Lima.", T, subject="Lima trips", embedding=_vec(1.0), **point)
    await _stored(heart, own_agent, FEB_TRIP, T, subject="Lima trips", embedding=_vec(0.9))
    assert await heart.facts.find_contradiction_candidates(limit=10) == []


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_f031_leaves_two_dated_events_alone_with_s_off(heart, own_agent, switch):
    """W on, S off: the text rule abstains when both facts are dated, so the intervals decide."""
    _flags(heart, s=False, **(EXACT if switch else MAIN))
    for day, sim in ((JAN_17, 1.0), (date(2026, 1, 20), 0.9)):
        point = {"valid_from": day, "valid_to": day, "event_date": day}
        await _stored(heart, own_agent, "The user visited Lima.", T, subject="Lima trips", embedding=_vec(sim), **point)
    assert len(await heart.facts.find_contradiction_candidates(limit=10)) == (0 if switch else 1)


def _axis_vec(i: int, base: float = 0.91) -> list[float]:
    """Pairwise cosine ``base`` between any two of these (distinct ``i``)."""
    v = [0.0] * 1536
    v[0] = math.sqrt(base)
    v[1 + i] = math.sqrt(1.0 - base)
    return v


@pytest.mark.postgres_only
async def test_f031_moves_past_many_different_period_pairs(heart, own_agent, monkeypatch):
    """Recheck #1067: 55 protected pairs tied at 0.91 ahead of one eligible pair at 0.78 returned 0, 0 at limit 10.

    Cycle by cycle through the sleep phase, a new handler each time (a restart), with an edit in between."""
    from nous.handlers.sleep_handler import SleepHandler

    _flags(heart, s=False, **EXACT)
    saved_heart_agent = heart.agent_id
    heart.agent_id = own_agent
    months = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October")
    visits = [
        await _stored(
            heart, own_agent, f"The user stayed in Lima in {m} 2026.", T, subject="Lima trips", embedding=_axis_vec(i)
        )
        for i, m in enumerate((*months, "November"))
    ]
    a = await _stored(heart, own_agent, PARIS, T, subject="Tim home", embedding=_vec(1.0))
    b = await _stored(heart, own_agent, BERLIN, T, subject="Tim home", embedding=_vec(0.78))
    llm = AsyncMock(return_value={"action": "KEEP_BOTH", "confidence": 0.9, "reason": "stub"})
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", llm)

    async def cycle() -> None:
        handler = SleepHandler(AsyncMock(), heart, heart.facts._settings, AsyncMock(), llm_client=object())
        assert await handler._phase_resolve_contradictions({}) is True

    try:
        await cycle()
        assert llm.await_count == 0  # 50 protected pairs read, none judged
        async with heart.db.session() as sess:  # an edit re-opens the January visit's ten pairs
            (await sess.get(Fact, visits[0].id)).content = "The user stayed in Lima in January 2026 with friends."
            await sess.commit()
        await cycle()
        assert llm.await_count == 1
        prompt = llm.await_args.kwargs["user_message"]
        assert "Paris" in prompt and "Berlin" in prompt
        async with heart.db.session() as sess:
            assert all([(await sess.get(Fact, f.id)).active for f in (*visits, a, b)])
    finally:
        heart.agent_id = saved_heart_agent


@pytest.mark.postgres_only
async def test_a_lost_skip_record_costs_only_a_reread(heart, own_agent, monkeypatch):
    _flags(heart, s=False, **EXACT)
    await _stored(heart, own_agent, FEB_TRIP, T, subject="Lima trips", embedding=_vec(1.0))
    await _stored(heart, own_agent, MAY_TRIP, T, subject="Lima trips", embedding=_vec(0.9))
    a = await _stored(heart, own_agent, PARIS, T, subject="Tim home", embedding=_vec(1.0))
    b = await _stored(heart, own_agent, BERLIN, T, subject="Tim home", embedding=_vec(0.85))
    q = "SELECT count(*) FROM nous_system.events WHERE agent_id = :a AND event_type = 'f031_period_skip'"
    with monkeypatch.context() as m:
        m.setattr(heart.facts, "_emit_event", AsyncMock(side_effect=RuntimeError("insert failed")))
        (pair,) = await heart.facts.find_contradiction_candidates(limit=10)
    assert {pair["fact1_id"], pair["fact2_id"]} == {a.id, b.id}
    async with heart.db.session() as sess:
        assert (await sess.execute(text(q), {"a": own_agent})).scalar_one() == 0
    assert len(await heart.facts.find_contradiction_candidates(limit=10)) == 1
    async with heart.db.session() as sess:
        assert (await sess.execute(text(q), {"a": own_agent})).scalar_one() == 1


LISBON_FROM = date(2024, 1, 1)
OVERLAPPING = {
    "two_open_states": [
        ("Tim lives in Paris.", {"valid_from": LISBON_FROM}),
        ("Tim lives in Berlin.", {"valid_from": date(2024, 6, 1)}),
    ],
    "visit_inside_state": [
        ("Tim lives in Lisbon.", {"valid_from": LISBON_FROM}),
        (
            "Tim visited Lisbon.",
            {"valid_from": date(2024, 3, 10), "valid_to": date(2024, 3, 10), "event_date": date(2024, 3, 10)},
        ),
    ],
}
VERDICTS = ["SUPERSEDE_A", "SUPERSEDE_B", "MERGE", "REMOVE_A", "REMOVE_B"]


async def _f031_pass(heart, own_agent, monkeypatch, verdict: str, rows, side_effect=None):
    """One F031 pass over a pair stored from ``rows``; the judge always returns ``verdict``. The rows' active flags."""
    from nous.handlers.sleep_handler import SleepHandler

    saved_heart_agent = heart.agent_id
    heart.agent_id = own_agent
    ids = [
        (await _stored(heart, own_agent, c, T, subject="Tim home", embedding=_vec(sim), **cols)).id
        for (c, cols), sim in zip(rows, (1.0, 0.9), strict=True)
    ]
    merged = "Tim lives in Paris, the capital of France."
    result = {"action": verdict, "confidence": 0.99, "reason": "stub", "merged_content": merged}

    async def judge(**_kw):
        if side_effect is not None:
            await side_effect(ids)
        return result

    llm = AsyncMock(side_effect=judge)
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", llm)
    handler = SleepHandler(AsyncMock(), heart, heart.facts._settings, AsyncMock(), llm_client=object())
    try:
        assert await handler._phase_resolve_contradictions({}) is True
        async with heart.db.session() as sess:
            return [(await sess.get(Fact, i)).active for i in ids], llm.await_count
    finally:
        heart.agent_id = saved_heart_agent


@pytest.mark.postgres_only
@pytest.mark.parametrize("case", list(OVERLAPPING))
@pytest.mark.parametrize("verdict", VERDICTS)
async def test_f031_verdict_alone_never_acts_on_an_overlapping_dated_pair(heart, own_agent, monkeypatch, case, verdict):
    _flags(heart, s=False, **EXACT)
    active, _judged = await _f031_pass(heart, own_agent, monkeypatch, verdict, OVERLAPPING[case])
    assert active == [True, True]


@pytest.mark.postgres_only
@pytest.mark.parametrize("verdict", VERDICTS)
async def test_f031_refuses_a_verdict_when_a_row_changed_during_judgment(heart, own_agent, monkeypatch, verdict):
    """Same interval and slot is judged; the judged row then moves its start, and the verdict no longer applies."""
    _flags(heart, s=False, **EXACT)
    same = [
        ("Tim lives in Paris.", {"valid_from": LISBON_FROM}),
        ("Tim lives in Paris, France.", {"valid_from": LISBON_FROM}),
    ]

    async def move_start(ids):
        async with heart.db.session() as sess:
            (await sess.get(Fact, ids[1])).valid_from = date(2024, 6, 1)
            await sess.commit()

    active, judged = await _f031_pass(heart, own_agent, monkeypatch, verdict, same, side_effect=move_start)
    assert judged == 1
    assert active == [True, True]


@pytest.mark.postgres_only
@pytest.mark.parametrize("verdict", ["SUPERSEDE_A", "MERGE", "REMOVE_B"])
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_f031_still_acts_on_one_assertion_for_one_interval(heart, own_agent, monkeypatch, switch, verdict):
    """Not a blanket keep-both: one claim (the same words) for one interval and slot merges. A SUPERSEDE or a
    REMOVE needs evidence no row carries yet (a correction, a degenerate text), so both stay.
    Off, an overlapping pair is judged as on main."""
    _flags(heart, s=False, **(EXACT if switch else MAIN))
    rows = (
        [
            ("Tim lives in Paris.", {"valid_from": LISBON_FROM}),
            ("tim lives in  Paris", {"valid_from": LISBON_FROM}),
        ]
        if switch
        else OVERLAPPING["two_open_states"]
    )
    active, judged = await _f031_pass(heart, own_agent, monkeypatch, verdict, rows)
    assert judged == 1
    if switch and verdict != "MERGE":
        assert active == [True, True]
    else:  # one row superseded or removed (whichever the pair put first), or both merged into a third
        assert sorted(active) == ([False, False] if verdict == "MERGE" else [False, True])


QUITO_LIMA = [
    ("Tim lives in Quito.", {"valid_from": LISBON_FROM}),
    ("Tim lives in Lima.", {"valid_from": LISBON_FROM}),
]


@pytest.mark.postgres_only
@pytest.mark.parametrize("verdict", VERDICTS)
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_f031_one_slot_and_interval_is_comparable_not_the_same_claim(
    heart, own_agent, monkeypatch, switch, verdict
):
    """Codex: two cities with one open start and one slot passed f031_refuses. On, no verdict acts on them:
    the texts state different things, and nothing displaces or disqualifies either. Off, main's behaviour."""
    _flags(heart, s=False, **(EXACT if switch else MAIN))
    active, judged = await _f031_pass(heart, own_agent, monkeypatch, verdict, QUITO_LIMA)
    assert judged == 1
    if switch:
        assert active == [True, True]
    else:
        assert sorted(active) == ([False, False] if verdict == "MERGE" else [False, True])


@pytest.mark.postgres_only
@pytest.mark.parametrize("verdict", VERDICTS)
async def test_f031_never_acts_on_an_inverted_interval_inside_a_wider_span(heart, own_agent, monkeypatch, verdict):
    _flags(heart, s=False, **EXACT)
    rows = [
        ("Tim lives in Quito.", {"valid_from": LISBON_FROM}),
        ("Tim stayed in Quito.", {"valid_from": date(2024, 3, 10), "valid_to": date(2024, 3, 1)}),
    ]
    active, _judged = await _f031_pass(heart, own_agent, monkeypatch, verdict, rows)
    assert active == [True, True]


@pytest.mark.postgres_only
@pytest.mark.parametrize("relation", [CONTRADICTION, UPDATE_NEW], ids=["contradiction", "update"])
@pytest.mark.parametrize("s", [True, False], ids=["s_on", "s_off"])
async def test_a_stored_inverted_interval_is_kept_on_the_write_path(heart, session, monkeypatch, relation, s):
    """Codex probe: a reversed interval inside a wider span was adjudicated, so a judged conflict replaced it.
    The schema drops a reversed valid_to on write, so the row is stored directly, as an old row would be."""
    _flags(heart, s=s, **EXACT)
    cls = _classifier(monkeypatch, heart, relation)
    inverted = Fact(
        id=uuid4(),
        agent_id=heart.facts.agent_id,
        content="Tim stayed in Quito, in the old town, for a week.",
        subject_key="tim",
        attribute_key="residence",
        valid_from=date(2024, 3, 10),
        valid_to=date(2024, 3, 1),
        learned_at=T,
        active=True,
    )
    session.add(inverted)
    await session.flush()
    new = await _keyed(heart, session, "Tim lives in Quito, Ecuador, near the old town.", valid_from=JAN)
    row = await _row(session, inverted.id)
    assert row.active and row.superseded_by is None
    assert (row.valid_from, row.valid_to) == (date(2024, 3, 10), date(2024, 3, 1))  # kept as stored
    assert (await _row(session, new)).active
    assert cls.await_count == 0  # never judged against it


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("second", "switch", "refused"),
    [
        ({"valid_from": LISBON_FROM}, True, False),
        ({"valid_from": date(2024, 6, 1)}, True, True),
        ({"valid_from": LISBON_FROM, "valid_to": date(2024, 5, 31)}, True, True),
        ({"valid_from": date(2024, 6, 1)}, False, False),
    ],
    ids=["same_interval", "different_start", "different_end", "switch_off"],
)
async def test_a_merge_of_different_intervals_is_refused(heart, own_agent, second, switch, refused):
    _flags(heart, s=False, **(EXACT if switch else MAIN))
    src = [
        (await _stored(heart, own_agent, c, T, **cols)).id
        for c, cols in (("Tim lives in Paris.", {"valid_from": LISBON_FROM}), ("Tim lives in Paris, France.", second))
    ]
    merged = (await _stored(heart, own_agent, "Tim lives in Paris, France.", T)).id
    async with heart.db.session() as sess:
        if refused:
            with pytest.raises(ValueError, match="different intervals"):
                await heart.facts.inherit_conflict_slot_keys(merged, src, sess, inherit_temporal=True)
        else:
            await heart.facts.inherit_conflict_slot_keys(merged, src, sess, inherit_temporal=True)
            await sess.commit()
            assert (await sess.get(Fact, merged)).valid_from == LISBON_FROM


@pytest.mark.postgres_only
async def test_a_period_skip_lapses_when_the_text_or_the_rule_changes(heart, own_agent, monkeypatch):
    _flags(heart, s=False, **EXACT)
    feb = await _stored(heart, own_agent, FEB_TRIP, T, subject="Lima trips", embedding=_vec(1.0))
    await _stored(heart, own_agent, MAY_TRIP, T, subject="Lima trips", embedding=_vec(0.9))

    async def skips() -> int:
        async with heart.db.session() as sess:
            q = "SELECT count(*) FROM nous_system.events WHERE agent_id = :a AND event_type = 'f031_period_skip'"
            return (await sess.execute(text(q), {"a": own_agent})).scalar_one()

    assert await heart.facts.find_contradiction_candidates(limit=10) == []
    assert await heart.facts.find_contradiction_candidates(limit=10) == []
    assert await skips() == 1  # the second pass read nothing
    monkeypatch.setattr("nous.heart.facts._F031_PERIOD_RULE", "next-rule")
    assert await heart.facts.find_contradiction_candidates(limit=10) == []
    assert await skips() == 2
    async with heart.db.session() as sess:
        (await sess.get(Fact, feb.id)).content = "The user stayed in Lima in May 2026."
        await sess.commit()
    assert len(await heart.facts.find_contradiction_candidates(limit=10)) == 1


@pytest.mark.postgres_only
async def test_f031_reads_a_one_day_event_with_its_end(heart, own_agent):
    """Codex P2: a dated one-day visit must not become an open interval covering May."""
    _flags(heart, s=False, **EXACT)
    day = date(2026, 2, 14)
    await _stored(
        heart,
        own_agent,
        "The user visited Lima.",
        T,
        subject="Lima trips",
        embedding=_vec(1.0),
        valid_from=day,
        valid_to=day,
        event_date=day,
    )
    await _stored(heart, own_agent, MAY_TRIP, T, subject="Lima trips", embedding=_vec(0.94))
    a = await _stored(heart, own_agent, PARIS, T, subject="Tim home", embedding=_vec(1.0))
    b = await _stored(heart, own_agent, BERLIN, T, subject="Tim home", embedding=_vec(0.85))
    (pair,) = await heart.facts.find_contradiction_candidates(limit=1)
    assert {pair["fact1_id"], pair["fact2_id"]} == {a.id, b.id}


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("w", "switch"), [(True, True), (False, True), (True, False)], ids=["on", "w_off", "switch_off"]
)
async def test_f027_skips_a_cluster_that_mixes_event_periods(heart, own_agent, monkeypatch, w, switch):
    from nous.handlers.sleep_handler import SleepHandler

    _flags(heart, s=False, **{**EXACT, "temporal_intervals_enabled": w, "temporal_exact_day_dates_enabled": switch})
    saved_heart_agent = heart.agent_id
    heart.agent_id = own_agent
    subject = f"Lima trips {uuid4().hex[:8]}"
    third = "The user likes the food in Lima."
    ids = [
        (await _stored(heart, own_agent, c, T, subject=subject, embedding=_vec(1.0))).id
        for c in (FEB_TRIP, MAY_TRIP, third)
    ]
    llm = AsyncMock(return_value={"should_merge": False, "refuse_reason": "stub", "confidence": 0.9})
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", llm)
    settings = heart.facts._settings.model_copy(
        update={"cluster_consolidation_min_facts": 3, "cluster_consolidation_max_facts": 10}
    )
    monkeypatch.setattr(heart, "settings", settings)
    handler = SleepHandler(AsyncMock(), heart, heart.facts._settings, AsyncMock(), llm_client=object())
    try:
        assert await handler._phase_cluster_consolidation({}) is True
        assert (llm.await_count == 0) is (w and switch)
        async with heart.db.session() as sess:
            assert [(await sess.get(Fact, i)).active for i in ids] == [True] * 3
    finally:
        heart.agent_id = saved_heart_agent
        async with heart.db.session() as sess:
            await sess.execute(text("DELETE FROM nous_system.events WHERE agent_id = :a"), {"a": own_agent})
            await sess.commit()


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_the_contradiction_scan_judges_the_next_row_past_a_different_period(heart, session, monkeypatch, switch):
    """Codex repro: a February row at 0.94 must not hide an opposing May statement at 0.90.
    Switch off: main's scan judges the nearest row only, the February one."""
    _flags(heart, s=False, r2=False, **(EXACT if switch else MAIN))
    monkeypatch.setattr(heart.facts, "_llm", object())
    cls = _classifier(monkeypatch, heart, CONTRADICTION)
    opposing = "The user did not stay in Lima in May 2026."
    feb = await heart.learn(
        FactInput(content=FEB_TRIP, source="user_stated"), session=session, precomputed_embedding=_vec(0.94)
    )
    opp = await heart.learn(
        FactInput(content=opposing, source="user_stated"), session=session, precomputed_embedding=_vec(0.9)
    )
    cls.reset_mock()
    probe = await heart.learn(
        FactInput(content=MAY_TRIP, source="user_stated"), session=session, precomputed_embedding=_vec(1.0)
    )
    assert cls.await_count == 1
    assert probe.contradiction_warning is not None
    assert probe.contradiction_warning.existing_fact_id == (opp.id if switch else feb.id)


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_a_one_day_event_never_closes_a_state(heart, session, monkeypatch, switch):
    """Replay: the visit was stored first; a move arriving after it started earlier and must stay open.
    Switch off: main closes the move the day before the visit."""
    _flags(heart, s=True, **(EXACT if switch else MAIN))
    monkeypatch.setattr(heart.facts, "_llm", object())
    _classifier(monkeypatch, heart, UPDATE_NEW)
    visit = await _keyed(heart, session, "Tim visited Lima on 2024-09-10.", event_date="2024-09-10")
    move = await _keyed(heart, session, BERLIN, valid_from=JUN)
    v, m = await _row(session, visit), await _row(session, move)
    assert v.active and m.active and (m.valid_to is None) is switch
