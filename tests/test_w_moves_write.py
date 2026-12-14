"""Exact-day dates (#1067), write path: moves are not folded into each other (Codex loss 1).

With the switch on, two facts with different structured starts are never confirmed as one
another's duplicate, and a one-day event or an undated month stay beside a span is a separate
fact, never judged against it. A judged UPDATE between two starts keeps both (under S the earlier
is closed the day before the later starts); a judged CONTRADICTION keeps both, flagged. Only a
validated CORRECTION verdict (the old claim and the corrected date, checked against both rows)
replaces, with lineage. With the switch off the write path is main's.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import select

from nous.heart.facts import FactManager
from nous.heart.schemas import FactInput
from nous.heart.temporal import Interval, compare_assertions, one_interval, restates
from nous.storage.models import Fact
from tests.test_temporal_supersession import (
    CONTRADICTION,
    EXACT,
    MAIN,
    UNRELATED,
    UPDATE_NEW,
    _classifier,
    _flags,
    _row,
    _stored,
    _vec,
    own_agent,  # noqa: F401 (fixture, used by name)
)

QUITO = "The office moved to Quito on 2026-01-15."
LIMA = "The office moved to Lima on 2026-04-01."
BOGOTA = "The office moved to Bogota on 2026-07-01."
MOVES = {QUITO: (date(2026, 1, 15), 1.0), LIMA: (date(2026, 4, 1), 0.99), BOGOTA: (date(2026, 7, 1), 0.98)}
TIMELINE = {QUITO: date(2026, 3, 31), LIMA: date(2026, 6, 30), BOGOTA: None}


def _setup(heart, monkeypatch, *, s: bool, keys: bool = False, switch: bool = True, verdict: dict = UPDATE_NEW):
    if not heart.facts.agent_id.startswith("test-t2-sweep-"):  # own_agent already isolates committed rows
        monkeypatch.setattr(heart.facts, "agent_id", f"test-w-moves-{uuid4()}")
    _flags(heart, s=s, r2=keys, **(EXACT if switch else MAIN))
    monkeypatch.setattr(heart.facts, "_llm", object())
    return _classifier(monkeypatch, heart, verdict)


async def _learn(heart, session, content: str, sim: float, *, keys: bool = False, **dates):
    slot = {"subject_key": "office", "attribute_key": "location"} if keys else {}
    detail = await heart.learn(
        FactInput(content=content, subject="office location", source="episode_summarizer", **slot, **dates),
        session=session,
        precomputed_embedding=_vec(sim),
    )
    return detail.id


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("order", list(permutations((QUITO, LIMA, BOGOTA))), ids="-".join)
async def test_three_moves_in_any_arrival_order_keep_one_timeline(heart, session, monkeypatch, order, s, keys):
    """Cosine >= 0.97 between every pair. S off: three open starts. S on: each closed the day before the next."""
    _setup(heart, monkeypatch, s=s, keys=keys)
    ids = {c: await _learn(heart, session, c, MOVES[c][1], keys=keys, valid_from=MOVES[c][0]) for c in order}
    assert len(set(ids.values())) == 3
    for content, fid in ids.items():
        row = await _row(session, fid)
        assert row.active and row.superseded_by is None, content
        assert row.valid_from == MOVES[content][0]
        assert row.valid_to == (TIMELINE[content] if s else None), content


JUNE_9 = "The user has been based in Lima since 2026-06-09."
JUNE_2 = "Correction: the user has been based in Lima since 2026-06-02, not June 9."
CORRECTED = {
    "relation": "CORRECTION",
    "current_fact": "new",
    "confidence": 0.9,
    "corrected_claim": "2026-06-09",
    "corrected_to": "2026-06-02",
}


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.usefixtures("own_agent")
async def test_a_corrected_start_replaces_the_first_with_lineage(heart, monkeypatch, s, keys):
    """A validated CORRECTION: no June 2-8 residence before a second one.
    Two commits, so statement order is known (one transaction gives both rows the same learned_at)."""
    _setup(heart, monkeypatch, s=s, keys=keys, verdict=CORRECTED)
    first = await _learn(heart, None, JUNE_9, 1.0, keys=keys, valid_from="2026-06-09")
    second = await _learn(heart, None, JUNE_2, 0.97, keys=keys, valid_from="2026-06-02")
    assert first != second
    async with heart.db.session() as session:
        old, new = await _row(session, first), await _row(session, second)
    assert old.active is False and old.superseded_by == second and old.valid_to is None
    assert new.active and (new.valid_from, new.valid_to) == (date(2026, 6, 2), None)


STATE = "The office moved to Quito on 2026-01-15."
VISIT = "The office team visited Quito on 2026-01-17."
STAY = "The office team stayed in Quito in February 2026."


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("state_first", [True, False], ids=["state_first", "state_last"])
@pytest.mark.parametrize("other", [VISIT, STAY], ids=["visit", "month_stay"])
async def test_a_visit_or_a_month_stay_inside_a_state_is_kept_beside_it(
    heart, session, monkeypatch, other, state_first, s
):
    """Cosine 0.97: neither is folded into the other nor judged against it, and neither gains the other's date."""
    cls = _setup(heart, monkeypatch, s=s)
    dated = {"event_date": "2026-01-17"} if other == VISIT else {}
    pair = [(STATE, 1.0, {"valid_from": "2026-01-15"}), (other, 0.97, dated)]
    ids = {c: await _learn(heart, session, c, sim, **d) for c, sim, d in (pair if state_first else pair[::-1])}
    assert len(set(ids.values())) == 2
    state, kept = await _row(session, ids[STATE]), await _row(session, ids[other])
    assert state.active and (state.valid_from, state.valid_to) == (date(2026, 1, 15), None)
    assert kept.active and kept.valid_from == (date(2026, 1, 17) if other == VISIT else None)
    assert cls.await_count == 0


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
async def test_a_later_point_never_ends_a_state(heart, session, monkeypatch, keys):
    """Codex repro: cosine 0.90, S on, a confident UPDATE favouring the Jan 17 visit. The state stays open."""
    _setup(heart, monkeypatch, s=True, keys=keys)
    state = await _learn(heart, session, STATE, 1.0, keys=keys, valid_from="2026-01-15")
    visit = await _learn(heart, session, VISIT, 0.9, keys=keys, event_date="2026-01-17")
    st, v = await _row(session, state), await _row(session, visit)
    assert st.active and st.superseded_by is None and st.valid_to is None
    assert v.active


@pytest.mark.postgres_only
async def test_apply_supersession_refuses_a_point_over_a_state(heart, session, monkeypatch):
    """The shared primitive's own guard, for any caller: no close, no deactivation."""
    _setup(heart, monkeypatch, s=True)
    state = await _learn(heart, session, STATE, 1.0, valid_from="2026-01-15")
    visit = await _learn(heart, session, "An unrelated visit on 2026-01-17.", 0.0, event_date="2026-01-17")
    assert await heart.facts.apply_supersession(visit, state, session) is False
    st = await _row(session, state)
    assert st.active and st.valid_to is None


@pytest.mark.postgres_only
async def test_with_the_switch_off_two_moves_fold_as_on_main(heart, session, monkeypatch):
    """Main: at cosine 0.97 the second open state is confirmed into the first, with no classifier call."""
    cls = _setup(heart, monkeypatch, s=False, switch=False)
    quito = await _learn(heart, session, QUITO, 1.0, valid_from="2026-01-15")
    bogota = await _learn(heart, session, BOGOTA, 0.97, valid_from="2026-07-01")
    assert bogota == quito
    row = await _row(session, quito)
    assert row.active and (row.valid_from, row.valid_to) == (date(2026, 1, 15), None)
    assert cls.await_count == 0


@pytest.mark.postgres_only
async def test_with_the_switch_off_an_undated_near_duplicate_is_confirmed_as_on_main(heart, session, monkeypatch):
    """Prod's configuration (W on, switch off): the dedup probe selects no content, and must not read it."""
    cls = _setup(heart, monkeypatch, s=False, switch=False)
    first = await _learn(heart, session, "The office is in the Torres building in Quito, second floor.", 1.0)
    again = await _learn(heart, session, "The office is on the second floor of the Torres building in Quito.", 0.97)
    assert again == first
    assert cls.await_count == 0


@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
@pytest.mark.parametrize(
    ("hit", "candidate"),
    [
        ((date(2026, 1, 15), None, None), (date(2026, 7, 1), None)),  # two moves
        ((date(2026, 1, 15), None, None), (date(2026, 1, 17), date(2026, 1, 17))),  # a visit inside the state
        ((date(2026, 1, 15), None, None), (date(2026, 1, 15), date(2026, 3, 31))),  # same start, another end
    ],
    ids=["different_starts", "visit_in_state", "same_start_other_end"],
)
async def test_leg1_never_confirms_a_different_assertion(hit, candidate, switch):
    from nous.handlers.fact_extractor import FactExtractor

    valid_from, valid_to, event_date = hit
    found = SimpleNamespace(
        id=uuid4(), content=QUITO, score=0.99, event_date=event_date, valid_from=valid_from, valid_to=valid_to
    )
    heart = MagicMock()
    heart.find_similar_facts = AsyncMock(return_value=[found])
    settings = SimpleNamespace(
        fact_dedup_tiebreaker_enabled=False,
        fact_dedup_threshold=0.92,
        temporal_extraction_enabled=True,
        temporal_intervals_enabled=True,
        temporal_exact_day_dates_enabled=switch,
    )
    ext = FactExtractor(heart=heart, settings=settings, bus=None, llm_client=None, dedup_via_search=True)
    interval = SimpleNamespace(valid_from=candidate[0], valid_to=candidate[1], event_date=candidate[1])
    canonical, distinct = await ext._resolve_dedup(BOGOTA, candidate[1], None, interval)
    assert canonical == (None if switch else found.id)
    assert distinct == []  # never excluded from the resolvers


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
async def test_native_dedup_never_confirms_the_same_start_with_another_end(heart, session, monkeypatch, s):
    """Codex: compare_assertions confirmed the same start with different ends that one_interval refused."""
    cls = _setup(heart, monkeypatch, s=s)
    open_ = await _learn(heart, session, "The office has been in Quito since 2026-01-15.", 1.0, valid_from="2026-01-15")
    closed = await _learn(
        heart,
        session,
        "The office was in Quito from 2026-01-15 to 2026-03-31.",
        0.97,
        valid_from="2026-01-15",
        valid_to="2026-03-31",
    )
    assert closed != open_
    o, c = await _row(session, open_), await _row(session, closed)
    assert o.active and c.active
    assert (o.valid_from, o.valid_to, c.valid_from, c.valid_to) == (
        date(2026, 1, 15),
        None,
        date(2026, 1, 15),
        date(2026, 3, 31),
    )
    assert cls.await_count == 0  # independent: never judged against each other


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize(
    ("dup", "folds"),
    [
        ({"valid_from": "2026-04-01"}, True),  # restates Lima: the stored row keeps the end S gave it
        ({"valid_from": "2026-04-01", "valid_to": "2026-05-31"}, False),  # another known end
        ({"valid_from": "2026-04-02"}, False),  # another start
        ({"valid_from": "2026-04-01", "subject_key": "office", "attribute_key": "head office"}, False),  # other slot
    ],
    ids=["same_start_open", "other_end", "other_start", "other_slot"],
)
async def test_native_dedup_confirms_a_restated_move_into_its_closed_row(heart, session, monkeypatch, dup, folds, keys):
    """W replay: under S, Bogota closes Lima, then an exact restatement of Lima (open, the same start) arrives.
    It is Lima, not a new open Lima beside it; Lima keeps its end. Another end, start or slot stays apart."""
    cls = _setup(heart, monkeypatch, s=True, keys=keys)
    lima = await _learn(heart, session, LIMA, 0.99, keys=keys, valid_from=MOVES[LIMA][0])
    await _learn(heart, session, BOGOTA, 0.98, keys=keys, valid_from=MOVES[BOGOTA][0])
    cls.return_value = CONTRADICTION  # a kept copy is flagged, never closes Lima
    monkeypatch.setattr(heart.facts, "is_distinct_fact", AsyncMock(return_value=False))  # keyed: the same value
    keyed = keys and "attribute_key" not in dup  # other_slot carries its own keys
    again = await _learn(heart, session, "The office relocated to Lima on 2026-04-01.", 0.99, keys=keyed, **dup)
    assert (again == lima) is folds
    row = await _row(session, lima)
    assert row.active and (row.valid_from, row.valid_to) == (date(2026, 4, 1), date(2026, 6, 30))


ACME_LIMA = "The Acme office moved to Lima on 2026-04-01."  # the replay's texts (test_w_arrival_order_replay)
ACME_BOGOTA = "The Acme office moved to Bogota on 2026-07-01."
KG = "The Acme crate weighed 5 kg on 2026-04-01."
ROUTE = "The Acme office moved from Lima to Quito on 2026-04-01."
ROUTE_REVERSED = "The Acme office moved from Quito to Lima on 2026-04-01."
BRANCH = "Lima opened a branch of Acme on 2026-04-01."
ANA = "Ana moved to the capital on 2026-04-01."
MAY_BRANCH = "May opened a branch of Acme on 2026-04-01."
KG_HALF = KG.replace("5 kg", ".5 kg")


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["unkeyed", "keyed"])
@pytest.mark.parametrize(
    ("first", "text", "start", "folds"),
    [
        (ACME_LIMA, "The Acme office relocated to Lima on 2026-04-01.", "2026-04-01", True),  # the replay's dup
        (ACME_LIMA, "The Acme office moved to Quito on 2026-04-01.", "2026-04-01", False),  # Codex: another city
        (ACME_LIMA, "The Acme office moved to Lima on 2026-06-30.", "2026-06-30", False),  # a restart on its last day
        # Codex release review 2026-12-13: each folded into one id with zero judgments
        (KG, KG.replace("5 kg", "5 mg"), "2026-04-01", False),
        (ROUTE, ROUTE_REVERSED, "2026-04-01", False),
        (BRANCH, BRANCH.replace("Lima", "Quito"), "2026-04-01", False),
        (ANA, ANA.replace("moved", "relocated"), "2026-04-01", True),  # positive control: only the verb differs
        # Codex before activation, item 2: a decimal point and a standalone month name are part of the claim
        (KG_HALF, KG, "2026-04-01", False),
        (MAY_BRANCH, MAY_BRANCH.replace("May", "June"), "2026-04-01", False),
        (MAY_BRANCH, MAY_BRANCH.replace("2026-04-01", "April 1, 2026"), "2026-04-01", True),  # a true duplicate
    ],
    ids=[
        *("replay_dup", "quito_same_start", "restart_june_30", "kg_mg", "route_reversed", "branch", "verb_only"),
        *("decimal_point", "month_name_value", "month_name_dup"),
    ],
)
@pytest.mark.parametrize("switch", [True, False], ids=["exact", "main"])
async def test_a_restatement_needs_the_same_claim_not_just_the_same_start(
    heart, session, monkeypatch, keys, first, text, start, folds, switch
):
    """Codex W-final item 1: an open claim with a closed row's start folded into it at cosine 0.99 because two
    missing keys compared equal (one Lima id, zero judgments). Now only the same value folds and keeps the end;
    another city, keyed or not, is a second row. With the switch off the write path is main's."""
    cls = _setup(heart, monkeypatch, s=True, keys=keys, switch=switch)
    lima = await _learn(heart, session, first, 0.99, keys=keys, valid_from="2026-04-01")
    await _learn(heart, session, ACME_BOGOTA, 0.98, keys=keys, valid_from="2026-07-01")
    cls.return_value = CONTRADICTION  # a kept claim is flagged, never closes Lima
    monkeypatch.setattr(heart.facts, "is_distinct_fact", AsyncMock(return_value=False))  # text alone decides
    again = await _learn(heart, session, text, 0.99, keys=keys, valid_from=start)
    row = await _row(session, lima)
    if not switch:  # main, as on f5556d76: a summary write folds by cosine, a keyed one replaces Lima
        assert (again == lima) is (not keys) and row.active is (not keys)
        return
    assert (again == lima) is folds
    assert row.active and (row.valid_from, row.valid_to) == (date(2026, 4, 1), date(2026, 6, 30))
    if not folds:
        other = await _row(session, again)
        assert other.active and other.content == text


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_native_dedup_never_confirms_an_undated_fact_into_an_inverted_row(heart, session, monkeypatch, switch):
    """An inverted row (stored directly: FactInput drops a reversed end) is never confirmed, even by an undated
    candidate, which compares no dates. Off, main's dedup confirms it."""
    _setup(heart, monkeypatch, s=False, switch=switch)
    inverted = await _stored(
        heart,
        heart.facts.agent_id,
        "The office was in Quito, in the old town.",
        datetime(2026, 11, 1, tzinfo=UTC),
        subject="office location",
        embedding=_vec(1.0),
        valid_from=date(2026, 3, 10),
        valid_to=date(2026, 3, 1),
    )
    again = await _learn(heart, session, "The office was in Quito, in the old town, for a while.", 0.97)
    assert (again != inverted.id) is switch
    row = await _row(session, inverted.id)
    assert row.active and (row.valid_from, row.valid_to) == (date(2026, 3, 10), date(2026, 3, 1))


@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_leg1_never_confirms_an_undated_fact_into_an_inverted_row(switch):
    from nous.handlers.fact_extractor import FactExtractor

    found = SimpleNamespace(
        id=uuid4(), content=QUITO, score=0.99, event_date=None, valid_from=date(2026, 3, 10), valid_to=date(2026, 3, 1)
    )
    heart = MagicMock()
    heart.find_similar_facts = AsyncMock(return_value=[found])
    settings = SimpleNamespace(
        fact_dedup_tiebreaker_enabled=False,
        fact_dedup_threshold=0.92,
        temporal_extraction_enabled=True,
        temporal_intervals_enabled=True,
        temporal_exact_day_dates_enabled=switch,
    )
    ext = FactExtractor(heart=heart, settings=settings, bus=None, llm_client=None, dedup_via_search=True)
    canonical, _distinct = await ext._resolve_dedup(BOGOTA, None, None, None)
    assert canonical == (None if switch else found.id)


D = date
OPEN_APR = Interval(D(2026, 4, 1), None)
POINT = SimpleNamespace(valid_from=D(2026, 1, 17), valid_to=D(2026, 1, 17), event_date=D(2026, 1, 17))
LEGACY_POINT = SimpleNamespace(valid_from=None, valid_to=None, event_date=D(2026, 1, 17))
UNDATED = Interval(None, None)


@pytest.mark.parametrize(
    ("a", "b", "b_text", "expected"),
    [
        (Interval(D(2026, 1, 15), None), Interval(D(2026, 7, 1), None), "", "adjudicate"),  # two moves
        (Interval(D(2026, 6, 9), None), Interval(D(2026, 6, 2), None), "", "adjudicate"),  # a corrected start
        (Interval(D(2026, 1, 15), None), Interval(D(2026, 1, 15), None), "", "confirm"),  # same start and kind
        # Equal interval: the same start with another end is never confirmed (no confirm path copies the end over).
        (Interval(D(2026, 1, 15), None), Interval(D(2026, 1, 15), D(2026, 3, 31)), "", "independent"),
        (Interval(D(2026, 1, 15), D(2026, 2, 28)), Interval(D(2026, 1, 15), D(2026, 3, 31)), "", "independent"),
        # An inverted interval (valid_to before valid_from) is never confirmed or judged, inside a wider span or not.
        (Interval(D(2026, 3, 10), D(2026, 3, 1)), Interval(D(2026, 1, 1), None), "", "independent"),
        (Interval(D(2026, 3, 10), D(2026, 3, 1)), UNDATED, "lives in Quito", "independent"),
        (Interval(D(2026, 1, 15), None), POINT, "", "independent"),  # a visit inside the state
        (Interval(D(2026, 1, 17), None), POINT, "", "independent"),  # a point and a state the same day
        (Interval(D(2026, 1, 15), None), LEGACY_POINT, "", "independent"),  # a point not yet backfilled
        (POINT, LEGACY_POINT, "", "confirm"),  # the same day
        (POINT, Interval(D(2026, 1, 18), D(2026, 1, 18)), "", "independent"),  # F075: another day
        (Interval(D(2023, 1, 1), D(2023, 3, 31)), Interval(D(2024, 6, 1), None), "", "independent"),  # share no day
        (Interval(D(2026, 1, 15), None), UNDATED, "stayed in Quito in February 2026", "independent"),  # month stay
        (Interval(D(2026, 1, 15), None), UNDATED, "lives in Quito", "confirm"),  # unknown date, no period
        (Interval(D(2026, 1, 15), None), UNDATED, "moved to Quito in January 2026", "confirm"),  # a move abstains
        (POINT, UNDATED, "stayed in Quito in January 2026", "confirm"),  # an unknown date is not a point
        (UNDATED, UNDATED, "", "confirm"),
    ],
)
def test_compare_assertions_case_table(a, b, b_text, expected):
    assert compare_assertions(a, b, "", b_text) == expected
    assert compare_assertions(b, a, b_text, "") == expected  # symmetric


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (Interval(D(2026, 1, 15), None), Interval(D(2026, 1, 15), None), True),  # one open interval
        (POINT, LEGACY_POINT, True),  # the same day, one not yet backfilled
        (UNDATED, UNDATED, True),
        (Interval(D(2026, 1, 15), None), Interval(D(2026, 1, 15), D(2026, 3, 31)), False),  # same start, other ends
        (Interval(D(2026, 3, 10), D(2026, 3, 1)), Interval(D(2026, 3, 10), D(2026, 3, 1)), False),  # inverted
        (Interval(D(2026, 1, 15), None), UNDATED, False),  # confirm, but dated beside undated
        (Interval(D(2026, 1, 15), None), Interval(D(2026, 7, 1), None), False),  # adjudicate
        (Interval(D(2026, 1, 15), None), POINT, False),  # independent
    ],
)
def test_one_interval_is_stricter_than_confirm(a, b, expected):
    """The destructive gate (F031, same_interval, F027's one assertion) over the same comparison."""
    assert one_interval([a, b]) is expected and one_interval([b, a]) is expected
    assert not expected or compare_assertions(a, b) == "confirm"
    if a.valid_from is not None and b.valid_from is not None:  # two dated rows: confirm and the gate agree
        assert (compare_assertions(a, b) == "confirm") is expected


@pytest.mark.parametrize(
    ("stored", "new", "expected"),
    [
        (Interval(D(2026, 4, 1), D(2026, 6, 30)), Interval(D(2026, 4, 1), None), True),  # a closed move restated
        (Interval(D(2026, 4, 1), None), Interval(D(2026, 4, 1), D(2026, 6, 30)), False),  # the stored row has no end
        (Interval(D(2026, 4, 1), D(2026, 6, 30)), Interval(D(2026, 4, 1), D(2026, 5, 31)), False),  # two known ends
        (Interval(D(2026, 4, 1), D(2026, 6, 30)), Interval(D(2026, 4, 2), None), False),  # another start
        (Interval(D(2026, 4, 1), D(2026, 4, 1)), Interval(D(2026, 4, 1), None), False),  # a point, not a state
        (POINT, Interval(D(2026, 1, 17), None), False),  # a point row carries its event_date
        # Codex #1070: a state a move closed on its first day (no event_date) is still a state
        (SimpleNamespace(valid_from=D(2026, 4, 1), valid_to=D(2026, 4, 1), event_date=None), OPEN_APR, True),
        (Interval(D(2026, 4, 10), D(2026, 4, 1)), Interval(D(2026, 4, 10), None), False),  # inverted
    ],
)
def test_restates_only_a_same_start_open_copy_of_a_closed_span(stored, new, expected):
    assert restates(stored, new, LIMA, "The office relocated to Lima on 2026-04-01.") is expected


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
async def test_a_state_closed_on_its_first_day_is_confirmed_by_its_restatement(heart, session, monkeypatch, keys):
    """Codex #1070: Bogota the next day closes Lima on Apr 1 (start == end). Replaying Lima folds into it."""
    cls = _setup(heart, monkeypatch, s=True, keys=keys)
    lima = await _learn(heart, session, LIMA, 0.99, keys=keys, valid_from="2026-04-01")
    await _learn(heart, session, BOGOTA, 0.98, keys=keys, valid_from="2026-04-02")
    assert (await _row(session, lima)).valid_to == date(2026, 4, 1)
    cls.return_value = CONTRADICTION  # a kept copy is flagged, never closes Lima
    monkeypatch.setattr(heart.facts, "is_distinct_fact", AsyncMock(return_value=False))
    assert await _learn(heart, session, LIMA, 0.99, keys=keys, valid_from="2026-04-01") == lima
    row = await _row(session, lima)
    assert row.active and (row.valid_from, row.valid_to) == (date(2026, 4, 1), date(2026, 4, 1))


FOURTH = "The Acme office has been on the fourth floor since 2026-04-01."
CLOSED, OPEN = Interval(D(2026, 4, 1), D(2026, 6, 30)), Interval(D(2026, 4, 1), None)


def _keyed(interval: Interval, subject: str | None, attribute: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        valid_from=interval.valid_from, valid_to=interval.valid_to, subject_key=subject, attribute_key=attribute
    )


@pytest.mark.parametrize(
    ("stored_text", "new_text", "stored_slot", "new_slot", "expected"),
    [
        (LIMA, "The office relocated to Lima on 2026-04-01.", None, None, True),  # one value, other words
        (LIMA, "The office moved to Lima on April 1, 2026.", None, None, True),  # another date phrase
        (LIMA, "The office moved to Quito on 2026-04-01.", None, None, False),  # Codex: missing keys, other city
        (LIMA, "The office moved to Quito on 2026-04-01.", ("office", "location"), ("office", "location"), False),
        (LIMA, LIMA, ("office", "location"), ("office", "head office"), False),  # another slot
        (LIMA, LIMA, ("office", None), ("office", None), False),  # a half key is no slot
        (LIMA, LIMA, None, ("office", "location"), False),  # one keyed, one not
        ("Revenue grew +5% from 2026-04-01.", "Revenue grew -5% from 2026-04-01.", None, None, False),  # signs
        ("the office moved on 2026-04-01.", "the office moved on 2026-04-01.", None, None, False),  # no value
        (LIMA, "The office moved from Lima on 2026-04-01.", None, None, False),  # a direction away
        (LIMA, "The office did not move to Lima on 2026-04-01.", None, None, False),  # a negation
        (FOURTH, "The Acme office has been on the fifth floor since 2026-04-01.", None, None, False),  # ordinals
        (FOURTH, "The Acme office has been on floor four since 2026-04-01.", None, None, False),  # a word less
        (FOURTH, "The Acme office is on the fourth floor from April 1, 2026.", None, None, False),  # "from" differs
        (FOURTH, "The Acme office sits on the fourth floor since 2026-04-01.", None, None, True),  # one ordinal
        # Codex release review 2026-12-13: a unit, the order of two values, the first word are part of the claim
        (KG, KG.replace("5 kg", "5 mg"), None, None, False),
        (KG, KG.replace("5 kg", "5 mg"), ("crate", "weight"), ("crate", "weight"), False),
        (ROUTE, ROUTE_REVERSED, None, None, False),
        (ROUTE, ROUTE_REVERSED, ("office", "location"), ("office", "location"), False),
        (BRANCH, BRANCH.replace("Lima", "Quito"), None, None, False),
        (BRANCH, BRANCH.replace("Lima", "Quito"), ("acme", "branch"), ("acme", "branch"), False),
        (ANA, ANA.replace("moved", "relocated"), None, None, True),  # only the verb differs: one claim
        (ANA, ANA.replace("Ana", "Eva"), None, None, False),  # a first word that is a value is read
        ("He moved to the capital on 2026-04-01.", "She moved to the capital on 2026-04-01.", None, None, False),
        (LIMA, LIMA.replace("The office", "the office"), None, None, True),  # a sentence-case "The"
        (ANA, ANA.replace("moved to", "lives in"), None, None, True),  # another verb of the fixed set
        (LIMA, LIMA.replace("moved", "has moved"), None, None, False),  # any other rewording keeps both
        # a symbol is part of the claim, never skipped
        ("The Acme fee was $5 on 2026-04-01.", "The Acme fee was €5 on 2026-04-01.", None, None, False),
        (
            "The Acme crate is under <5 kg on 2026-04-01.",
            "The Acme crate is under >5 kg on 2026-04-01.",
            None,
            None,
            False,
        ),
        ("Acme switched to C++ on 2026-04-01.", "Acme switched to C on 2026-04-01.", None, None, False),
        ("The Acme beam is 5' on 2026-04-01.", 'The Acme beam is 5" on 2026-04-01.', None, None, False),
        # Codex before activation, item 2
        (KG_HALF, KG, None, None, False),
        (KG_HALF, KG_HALF.replace("2026-04-01", "April 1, 2026"), None, None, True),
        (MAY_BRANCH, MAY_BRANCH.replace("May", "June"), None, None, False),
        (MAY_BRANCH, MAY_BRANCH.replace("2026-04-01", "April 1, 2026"), None, None, True),
        ("The office moved to Lima in May.", "The office moved to Lima in June.", None, None, False),
    ],
    ids=[
        *("relocated", "month_name", "quito", "quito_keyed", "other_slot", "half_key", "one_keyed", "sign", "none"),
        *("from", "not", "fourth_fifth", "fourth_four", "fourth_from", "fourth_same"),
        *("kg_mg", "kg_mg_keyed", "route_reversed", "route_reversed_keyed", "branch", "branch_keyed"),
        *("verb_only", "first_word_value", "pronoun", "sentence_case", "lives_in", "other_rewording"),
        *("currency", "less_more", "c_plus_plus", "feet_inches"),
        *("decimal_point", "decimal_point_dup", "month_name_value", "month_name_dup", "bare_months"),
    ],
)
def test_restates_needs_positive_evidence_of_one_claim(stored_text, new_text, stored_slot, new_slot, expected):
    """Codex W-final item 1: the same start and two missing keys are not one claim; the texts must state one value."""
    stored, new = _keyed(CLOSED, *(stored_slot or (None, None))), _keyed(OPEN, *(new_slot or (None, None)))
    assert restates(stored, new, stored_text, new_text) is expected


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
async def test_the_direct_band_action_never_replaces_a_move(heart, session, monkeypatch, s):
    """Dedup at 0.85 put a 0.90 pair in the band action, which superseded Bogota by an earlier Quito. Now the
    pair reaches the contradiction scan as a move (subject "unknown": no subject resolver)."""
    cls = _setup(heart, monkeypatch, s=s)
    _flags(heart, s=s, r2=False, fact_native_cosine_threshold=0.85, **EXACT)
    monkeypatch.setattr(heart.facts, "_band_budget_ok", lambda: True)
    ids = []
    for content, sim in ((BOGOTA, 1.0), (QUITO, 0.9)):
        detail = await heart.learn(
            FactInput(content=content, subject="unknown", source="user_stated", valid_from=MOVES[content][0]),
            session=session,
            precomputed_embedding=_vec(sim),
        )
        ids.append(detail.id)
    b, q = await _row(session, ids[0]), await _row(session, ids[1])
    assert b.active and b.superseded_by is None and b.valid_to is None
    assert q.active and q.valid_to == (date(2026, 6, 30) if s else None)
    assert cls.await_count == 1


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
async def test_an_unjudged_subject_replacement_is_judged_for_different_starts(heart, session, monkeypatch, s):
    """Dedup off (0.99), cosine 0.97: the subject path replaced Bogota by the late Quito without a verdict."""
    cls = _setup(heart, monkeypatch, s=s)
    _flags(heart, s=s, r2=False, fact_native_cosine_threshold=0.99, **EXACT)
    bogota = await _learn(heart, session, BOGOTA, 1.0, valid_from=MOVES[BOGOTA][0])
    quito = await _learn(heart, session, QUITO, 0.97, valid_from=MOVES[QUITO][0])
    b, q = await _row(session, bogota), await _row(session, quito)
    assert cls.await_count == 1
    assert b.active and b.superseded_by is None and b.valid_to is None
    assert q.active and q.valid_to == (date(2026, 6, 30) if s else None)


@pytest.mark.postgres_only
async def test_a_late_middle_move_repairs_an_inactive_predecessor(heart, session, monkeypatch):
    """Old data (switch off, S on): Bogota superseded Quito and closed it on Jun 30. Lima arrives with the switch
    on and closes Quito the day before Apr 1, though Quito is inactive."""
    _setup(heart, monkeypatch, s=True, switch=False)
    quito = await _learn(heart, session, QUITO, 1.0, valid_from=MOVES[QUITO][0])
    bogota = await _learn(heart, session, BOGOTA, 0.9, valid_from=MOVES[BOGOTA][0])
    q = await _row(session, quito)
    assert q.active is False and q.superseded_by == bogota and q.valid_to == date(2026, 6, 30)
    _flags(heart, s=True, r2=False, **EXACT)
    lima = await _learn(heart, session, LIMA, 0.95, valid_from=MOVES[LIMA][0])
    q, li, b = await _row(session, quito), await _row(session, lima), await _row(session, bogota)
    assert q.valid_to == date(2026, 3, 31) and q.superseded_by == bogota
    assert li.active and li.valid_to == date(2026, 6, 30)
    assert b.active and b.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("sim", [0.92, 0.99], ids=["successor_nearest", "predecessor_nearest"])
async def test_a_late_middle_move_without_a_subject_repairs_both_neighbours(heart, session, monkeypatch, sim):
    """Codex #1070: subject "unknown" (no subject resolver). Quito and Bogota first (Quito closed Jun 30), then
    Lima. The scan judged only the nearest of the two and left the other overlapping Lima."""
    cls = _setup(heart, monkeypatch, s=True)
    ids = {}
    for content, vec in ((QUITO, 1.0), (BOGOTA, 0.9), (LIMA, sim)):
        detail = await heart.learn(
            FactInput(content=content, subject="unknown", source="user_stated", valid_from=MOVES[content][0]),
            session=session,
            precomputed_embedding=_vec(vec),
        )
        ids[content] = detail.id
    await session.flush()  # the last change is pending: _row's refresh would discard it, a commit writes it
    for content, end in TIMELINE.items():
        row = await _row(session, ids[content])
        assert row.active and row.superseded_by is None and row.valid_to == end, content
    assert cls.await_count == 3


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("verdict", "first", "second"),
    [
        (UPDATE_NEW, (QUITO, D(2026, 1, 15)), (BOGOTA, D(2026, 7, 1))),
        (CORRECTED, (JUNE_9, D(2026, 6, 9)), (JUNE_2, D(2026, 6, 2))),
    ],
    ids=["move", "correction"],
)
@pytest.mark.usefixtures("own_agent")
async def test_the_keyed_sweep_resolves_different_starts_by_verdict(heart, monkeypatch, verdict, first, second):
    from datetime import UTC, datetime

    _flags(heart, s=True, **EXACT)
    _classifier(monkeypatch, heart, verdict)
    agent = heart.facts.agent_id
    old = await _stored(heart, agent, first[0], datetime(2026, 11, 1, tzinfo=UTC), valid_from=first[1])
    new = await _stored(heart, agent, second[0], datetime(2026, 11, 2, tzinfo=UTC), valid_from=second[1])
    pairs = await heart.facts.find_key_conflict_pairs(limit=10)
    assert [(p["id1"], p["id2"]) for p in pairs] == [(old.id, new.id)]
    p = pairs[0]
    superseded = await heart.facts.resolve_key_conflict_pair(p["id1"], p["id2"], p["c1"], p["c2"])
    async with heart.db.session() as s:
        o, n = await s.get(Fact, old.id), await s.get(Fact, new.id)
    assert n.active and n.valid_to is None
    if verdict is UPDATE_NEW:  # a move: both stay, the earlier closed
        assert superseded is False and o.active and o.valid_to == D(2026, 6, 30)
        assert await heart.facts.find_key_conflict_pairs(limit=10) == []  # converged under S
    else:  # a corrected start: the later statement wins although its start is earlier, no end stamped
        assert superseded is True and o.active is False and o.superseded_by == new.id and o.valid_to is None


# Live gate 2026-12-14: the list extractor wrote a correction as "... (corrected from <old day>)".
CORRECTED_FROM = "The user has been based in Lima since 2026-06-02 (corrected from June 9)."
CORRECTED_FROM_OTHER = "The user has been based in Lima since 2026-06-02 (corrected from June 7)."  # not the old day
# res-3's wording (Codex round 7): words naming the earlier statement sit between "from" and the old day
CORRECTED_FROM_EARLIER = JUNE_9.replace("2026-06-09.", "2026-06-02 (corrected from the earlier stated June 9).")
# another milestone on the old day is not the old claim
CORRECTED_FROM_MILESTONE = JUNE_9.replace("2026-06-09.", "2026-06-02 (corrected from the lease signing on June 9).")


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("path", ["write", "sweep"])
@pytest.mark.parametrize(
    ("text", "replaced"),
    [
        (CORRECTED_FROM, True),
        (CORRECTED_FROM_EARLIER, True),
        (CORRECTED_FROM_OTHER, False),
        (CORRECTED_FROM_MILESTONE, False),
    ],
    ids=["corrected_from", "earlier_stated", "other_day", "milestone"],
)
@pytest.mark.usefixtures("own_agent")
async def test_corrected_from_retracts_the_old_day_on_both_keyed_paths(heart, monkeypatch, s, path, text, replaced):
    if path == "write":
        _setup(heart, monkeypatch, s=s, keys=True, verdict=CORRECTED)
        a = await _learn(heart, None, JUNE_9, 1.0, keys=True, valid_from="2026-06-09")
        b = await _learn(heart, None, text, 0.97, keys=True, valid_from="2026-06-02")
    else:
        _flags(heart, s=s, **EXACT)
        _classifier(monkeypatch, heart, CORRECTED)
        agent = heart.facts.agent_id
        a = (await _stored(heart, agent, JUNE_9, datetime(2026, 11, 1, tzinfo=UTC), valid_from=D(2026, 6, 9))).id
        b = (await _stored(heart, agent, text, datetime(2026, 11, 2, tzinfo=UTC), valid_from=D(2026, 6, 2))).id
        (p,) = await heart.facts.find_key_conflict_pairs(limit=10)
        assert await heart.facts.resolve_key_conflict_pair(p["id1"], p["id2"], p["c1"], p["c2"]) is replaced
    async with heart.db.session() as session:
        old, new = await _row(session, a), await _row(session, b)
    assert (old.active is False and old.superseded_by == b) is replaced
    assert old.active is not replaced and new.active


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_with_the_switch_off_the_keyed_sweep_supersedes_a_move_as_on_main(heart, monkeypatch):
    """W on, switch off, S on: main's sweep supersedes the earlier start and closes it the day before."""
    from datetime import UTC, datetime

    _flags(heart, s=True, **MAIN)
    _classifier(monkeypatch, heart, UPDATE_NEW)
    agent = heart.facts.agent_id
    old = await _stored(heart, agent, QUITO, datetime(2026, 11, 1, tzinfo=UTC), valid_from=D(2026, 1, 15))
    new = await _stored(heart, agent, BOGOTA, datetime(2026, 11, 2, tzinfo=UTC), valid_from=D(2026, 7, 1))
    pairs = await heart.facts.find_key_conflict_pairs(limit=10)
    assert [(p["id1"], p["id2"]) for p in pairs] == [(old.id, new.id)]
    p = pairs[0]
    assert await heart.facts.resolve_key_conflict_pair(p["id1"], p["id2"], p["c1"], p["c2"]) is True
    async with heart.db.session() as s:
        o, n = await s.get(Fact, old.id), await s.get(Fact, new.id)
    assert o.active is False and o.superseded_by == new.id and o.valid_to == D(2026, 6, 30)
    assert n.active and n.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
async def test_an_unsure_verdict_on_two_starts_keeps_both_without_ends(heart, session, monkeypatch, keys):
    """S on, CONTRADICTION at 0.6 on the same city since Jan 10 vs Jan 15: neither replaced, nor closed by date."""
    _setup(heart, monkeypatch, s=True, keys=keys, verdict={**CONTRADICTION, "confidence": 0.6})
    first = await _learn(heart, session, QUITO, 1.0, keys=keys, valid_from="2026-01-15")
    amb = await _learn(
        heart, session, "The office has been in Quito since 2026-01-10.", 0.97, keys=keys, valid_from="2026-01-10"
    )
    assert first != amb
    for fid in (first, amb):
        row = await _row(session, fid)
        assert row.active and row.superseded_by is None and row.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("correction", [False, True], ids=["move", "correction"])
@pytest.mark.usefixtures("own_agent")
async def test_the_summary_route_with_no_subject_judges_different_starts_above_the_band(heart, monkeypatch, correction):
    """Subject "unknown", no keys, cosine 0.97: no resolver but the contradiction scan, which now takes the pair."""
    verdict = CORRECTED if correction else UPDATE_NEW
    cls = _setup(heart, monkeypatch, s=True, verdict=verdict)
    pair = (
        [(JUNE_9, "2026-06-09"), (JUNE_2, "2026-06-02")]
        if correction
        else [(BOGOTA, "2026-07-01"), (QUITO, "2026-01-15")]
    )
    ids = []
    for (content, start), sim in zip(pair, (1.0, 0.97), strict=True):
        detail = await heart.learn(
            FactInput(content=content, subject="unknown", source="episode_summarizer", valid_from=start),
            precomputed_embedding=_vec(sim),
        )
        ids.append(detail.id)
    assert ids[0] != ids[1] and cls.await_count == 1
    async with heart.db.session() as session:
        first, second = await _row(session, ids[0]), await _row(session, ids[1])
    if correction:
        assert first.active is False and first.superseded_by == second.id and first.valid_to is None
        assert second.active and second.valid_to is None
    else:
        assert first.active and first.superseded_by is None and first.valid_to is None
        assert second.active and second.valid_to == date(2026, 6, 30)


QUITO_SINCE_10 = "The office has been in Quito since 2026-01-10."


async def _pair(heart, first: tuple[str, str], second: tuple[str, str], keys: bool, sim=0.97, point=False):
    """Two commits, so statement order is known. ``point``: the first is a one-day event. Returns (old, new)."""
    a = await _learn(heart, None, first[0], 1.0, keys=keys, **{"event_date" if point else "valid_from": first[1]})
    b = await _learn(heart, None, second[0], sim, keys=keys, valid_from=second[1])
    assert a != b
    async with heart.db.session() as session:
        return await _row(session, a), await _row(session, b)


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize(
    "second",
    [(BOGOTA, "2026-07-01"), (QUITO_SINCE_10, "2026-01-10")],
    ids=["mislabelled_move", "ambiguous_same_city_start"],
)
@pytest.mark.usefixtures("own_agent")
async def test_a_contradiction_between_two_starts_keeps_both_flagged(heart, monkeypatch, second, s, keys):
    """Codex item 2: a CONTRADICTION at 0.99 is no evidence of a correction, so statement order no longer retires
    the first start. Both stay open and active, flagged."""
    _setup(heart, monkeypatch, s=s, keys=keys, verdict={**CONTRADICTION, "confidence": 0.99})
    old, new = await _pair(heart, (QUITO, "2026-01-15"), second, keys)
    assert old.active and old.superseded_by is None and old.valid_to is None
    assert new.active and new.superseded_by is None and new.valid_to is None
    assert new.contradiction_of == old.id


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize(
    "verdict",
    [
        {**CORRECTED, "corrected_claim": "2026-01-15"},  # names another claim's date, not this row's
        {**CORRECTED, "corrected_to": "2026-06-09"},  # restates the old date
        {**CORRECTED, "corrected_to": "2026-06-03"},  # a date the new row does not start on
        {**CORRECTED, "corrected_claim": "Lima", "corrected_to": "Cusco"},  # a value the new text never says
        {**CORRECTED, "corrected_claim": "", "corrected_to": ""},  # names nothing
        {**CORRECTED, "confidence": 0.7},
        {**CORRECTED, "current_fact": "old"},
    ],
    ids=["wrong_row", "same_date", "other_date", "value_not_said", "empty", "unsure", "current_old"],
)
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_that_does_not_validate_keeps_both_flagged(heart, monkeypatch, verdict, s, keys):
    _setup(heart, monkeypatch, s=s, keys=keys, verdict=verdict)
    old, new = await _pair(heart, (JUNE_9, "2026-06-09"), (JUNE_2, "2026-06-02"), keys)
    assert old.active and old.superseded_by is None and old.valid_to is None
    assert new.active and new.superseded_by is None
    assert new.contradiction_of == old.id


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize(
    ("first", "second", "verdict"),
    [
        # Codex: a sentence of two moves restates the first day without retracting it
        (
            (LIMA, "2026-04-01"),
            ("The office moved to Lima on April 1 and then to Quito on July 1.", "2026-07-01"),
            {**CORRECTED, "corrected_claim": "2026-04-01", "corrected_to": "2026-07-01"},
        ),
        # the written year contradicts the corrected dates
        ((JUNE_9, "2026-06-09"), ("Correction: in Lima since June 2, 2025, not June 9.", "2026-06-02"), CORRECTED),
    ],
    ids=["two_moves_no_retraction", "conflicting_year"],
)
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_the_new_text_does_not_retract_cleanly_keeps_both_flagged(
    heart, monkeypatch, first, second, verdict, keys
):
    _setup(heart, monkeypatch, s=True, keys=keys, verdict=verdict)
    old, new = await _pair(heart, first, second, keys)
    assert old.active and old.superseded_by is None
    assert new.active and new.contradiction_of == old.id


POINT_CORRECTION = "Correction: the office has been in Quito since 2026-01-10, not January 15."


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("start", ["2026-01-10", "2026-01-20"], ids=["state_holds_the_point", "codex_1070_after"])
@pytest.mark.usefixtures("own_agent")
async def test_an_old_point_is_replaced_by_a_validated_correction_to_a_state(heart, monkeypatch, s, keys, start):
    """Old point -> new state: judged only because the new text names the point's day, and replaced only by a
    validated CORRECTION. The point keeps its own day and its history. Codex #1070: a state starting after the
    point shares no day with it, which under S coexists; the correction still gets through."""
    verdict = {**CORRECTED, "corrected_claim": "2026-01-15", "corrected_to": start}
    cls = _setup(heart, monkeypatch, s=s, keys=keys, verdict=verdict)
    text = POINT_CORRECTION.replace("2026-01-10", start)
    old, new = await _pair(heart, (QUITO, "2026-01-15"), (text, start), keys, point=True)
    assert cls.await_count == 1
    assert old.active is False and old.superseded_by == new.id
    assert (old.valid_from, old.valid_to) == (D(2026, 1, 15), D(2026, 1, 15))
    assert new.active and (new.valid_from, new.valid_to) == (D.fromisoformat(start), None)


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.usefixtures("own_agent")
async def test_an_old_point_and_a_state_kept_on_any_other_verdict(heart, monkeypatch, keys):
    """The same pair judged a CONTRADICTION at 0.99: a point beside a span is never replaced or flagged by it."""
    _setup(heart, monkeypatch, s=True, keys=keys, verdict={**CONTRADICTION, "confidence": 0.99})
    old, new = await _pair(heart, (QUITO, "2026-01-15"), (POINT_CORRECTION, "2026-01-10"), keys, point=True)
    assert old.active and old.superseded_by is None and new.active and new.contradiction_of is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.usefixtures("own_agent")
async def test_with_the_switch_off_a_contradiction_resolves_as_on_main(heart, monkeypatch, s, keys):
    """Switch off, judged band (cosine 0.90): main resolves a confident CONTRADICTION by statement order."""
    cls = _setup(heart, monkeypatch, s=s, keys=keys, switch=False, verdict={**CONTRADICTION, "confidence": 0.99})
    old, new = await _pair(heart, (QUITO, "2026-01-15"), (BOGOTA, "2026-07-01"), keys, sim=0.9)
    assert cls.await_count >= 1
    assert old.active is False and old.superseded_by == new.id
    assert old.valid_to == (D(2026, 6, 30) if s else None)
    assert new.active and new.valid_to is None


# sha256 of main's (3e000658) classifier prompt template and schema: the switch-off leaf call must not change.
_MAIN_PROMPT_SHA = "474d2c64e8fdddad75d6ecdd04389178313fd03d61b8d080e9367ae40b43a48a"
_MAIN_SCHEMA_SHA = "ed580a660f518ee9691569663d62ec94be46f2bc452040aa2000b5fba56b7d05"


@pytest.mark.parametrize("switch", [False, True], ids=["switch_off", "switch_on"])
async def test_the_classifier_offers_a_correction_only_with_the_switch_on(monkeypatch, switch):
    import hashlib
    import json

    import nous.handlers
    from nous.heart import facts as F

    leaf = AsyncMock(return_value=None)
    monkeypatch.setattr(nous.handlers, "call_background_llm_structured", leaf)
    fm = F.FactManager.__new__(F.FactManager)
    fm._llm, fm._llm_model, fm._settings = object(), "m", SimpleNamespace(**(EXACT if switch else MAIN))
    await fm._classify_fact_pair("OLD", "NEW")
    kw = leaf.await_args.kwargs
    base, schema = F._SUPERSESSION_CLASSIFIER_PROMPT_TEMPLATE, F._SUPERSESSION_CLASSIFIER_SCHEMA
    assert hashlib.sha256(base.encode()).hexdigest() == _MAIN_PROMPT_SHA
    assert hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest() == _MAIN_SCHEMA_SHA
    if switch:
        assert kw["user_message"].startswith(base.format(old="OLD", new="NEW")) and "CORRECTION" in kw["user_message"]
        assert "CORRECTION" in kw["output_schema"]["properties"]["relation"]["enum"]
    else:
        assert kw["user_message"] == base.format(old="OLD", new="NEW") and kw["output_schema"] is schema


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("since 2026-01-10, not January 15.", True),
        ("not Jan. 15", True),
        ("not the 15th of January", True),
        ("moved on 2026-01-15", True),
        ("since January 150", False),
        ("visited on January 17", False),
        ("115 January", False),
    ],
)
def test_names_day(text, named):
    from nous.heart.temporal import named_days, names_day

    assert names_day(text, D(2026, 1, 15)) is named
    isos, month_days = named_days(text)  # the subject path's lookup finds the same day
    assert (D(2026, 1, 15) in isos or "01-15" in month_days) is named


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize(
    ("second", "to"),
    [((BOGOTA, "2026-07-01"), "2026-07-01"), ((QUITO_SINCE_10, "2026-01-10"), "2026-01-10")],
    ids=["move", "ambiguous_same_city_start"],
)
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_whose_new_text_never_names_the_old_day_keeps_both_flagged(
    heart, monkeypatch, second, to, keys
):
    """A judge that copies both starts into a CORRECTION at 0.99 is not enough: the new text must restate the claim."""
    verdict = {**CORRECTED, "confidence": 0.99, "corrected_claim": "2026-01-15", "corrected_to": to}
    _setup(heart, monkeypatch, s=True, keys=keys, verdict=verdict)
    old, new = await _pair(heart, (QUITO, "2026-01-15"), second, keys)
    assert old.active and old.superseded_by is None and new.active
    assert new.contradiction_of == old.id


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("keys", "band"), [(False, False), (True, False), (False, True)], ids=["subject", "keyed", "dedup_band"]
)
@pytest.mark.usefixtures("own_agent")
async def test_with_the_switch_off_a_correction_verdict_is_an_unknown_label_as_on_main(heart, monkeypatch, keys, band):
    """Switch off, cosine 0.90: a stray CORRECTION neither replaces nor flags. In the dedup band (threshold 0.85)
    main confirms the second into the first."""
    _setup(heart, monkeypatch, s=True, keys=keys, switch=False, verdict=CORRECTED)
    if band:
        _flags(heart, s=True, r2=False, fact_native_cosine_threshold=0.85, **MAIN)
        monkeypatch.setattr(heart.facts, "_band_budget_ok", lambda: True)
    a = await _learn(heart, None, JUNE_9, 1.0, keys=keys, valid_from="2026-06-09")
    b = await _learn(heart, None, JUNE_2, 0.9, keys=keys, valid_from="2026-06-02")
    if band:
        assert a == b
        return
    async with heart.db.session() as session:
        old, new = await _row(session, a), await _row(session, b)
    assert old.active and old.superseded_by is None and new.active and new.contradiction_of is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("point", [False, True], ids=["corrected_start", "old_point"])
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_in_the_judged_band_with_a_low_dedup_threshold(heart, monkeypatch, point):
    """Prod-like dedup (0.85) and cosine 0.90, subject path, S on."""
    first, second = (
        ((QUITO, "2026-01-15"), (POINT_CORRECTION, "2026-01-10"))
        if point
        else (
            (JUNE_9, "2026-06-09"),
            (JUNE_2, "2026-06-02"),
        )
    )
    verdict = {**CORRECTED, "corrected_claim": first[1], "corrected_to": second[1]}
    _setup(heart, monkeypatch, s=True, verdict=verdict)
    _flags(heart, s=True, r2=False, fact_native_cosine_threshold=0.85, **EXACT)
    monkeypatch.setattr(heart.facts, "_band_budget_ok", lambda: True)
    old, new = await _pair(heart, first, second, False, sim=0.9, point=point)
    assert old.active is False and old.superseded_by == new.id
    assert new.active and (new.valid_from, new.valid_to) == (date.fromisoformat(second[1]), None)


def _axis(sim: float, axis: int) -> list[float]:
    """A unit vector at cosine ``sim`` to e0, off along its own ``axis``."""
    v = [0.0] * 1536
    v[0], v[axis] = sim, (1 - sim * sim) ** 0.5
    return v


CROWD_CORRECTION = "Correction: the office moved to Quito on 2026-01-12, not on 2026-01-15."


@pytest.mark.postgres_only
@pytest.mark.parametrize("point", [False, True], ids=["state", "old_point"])
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
@pytest.mark.parametrize("keys", [False, True], ids=["summary", "list"])
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_reaches_the_row_it_names_behind_five_nearer_rows(heart, monkeypatch, keys, switch, point):
    """W replay, summary and list routes (R2 off): 21 same-subject rows sit nearer the correction than Quito, so
    the subject path's nearest-five never judged Quito. Switch on, the one row whose start the correction names is
    found by its day, judged first within the five, and replaced; switch off, main judges the nearest five only."""
    agent = heart.facts.agent_id
    verdict = {**CORRECTED, "corrected_claim": "2026-01-15", "corrected_to": "2026-01-12"}
    cls = _setup(heart, monkeypatch, s=False, keys=keys, switch=switch)
    cls.side_effect = lambda old, new: verdict if old == QUITO else {**UPDATE_NEW, "relation": "UNRELATED"}
    _flags(heart, s=False, r2=False, **(EXACT if switch else MAIN))
    slot = {"subject_key": "office", "attribute_key": "location"} if keys else {}
    dates = {"event_date": D(2026, 1, 15)} if point else {"valid_from": D(2026, 1, 15)}
    async with heart.db.session() as s:  # stored directly: no write-time judging among them
        quito = Fact(agent_id=agent, content=QUITO, subject="office location", embedding=_axis(0.85, 10), **slot)
        quito.learned_at, quito.active, quito.category = datetime(2026, 11, 1, tzinfo=UTC), True, "technical"
        for k, v in dates.items():
            setattr(quito, k, v)
        if point:
            quito.valid_from = quito.valid_to = D(2026, 1, 15)
        s.add(quito)
        for i in range(21):
            row = Fact(
                agent_id=agent,
                content=f"The office has desk number {i + 1}.",
                subject="office location",
                embedding=_axis(0.9 + 0.002 * i, 20 + i),
                learned_at=datetime(2026, 11, 2, tzinfo=UTC),
                active=True,
                category="technical",
                **slot,
            )
            s.add(row)
        await s.commit()
        quito_id = quito.id
    detail = await heart.learn(
        FactInput(
            content=CROWD_CORRECTION,
            subject="office location",
            source="episode_summarizer",
            valid_from=D(2026, 1, 12),
            **slot,
        ),
        precomputed_embedding=_axis(1.0, 1),
    )
    judged = [c.args[0] for c in cls.await_args_list]
    async with heart.db.session() as session:
        old = await _row(session, quito_id)
    if switch:
        assert QUITO in judged and len(judged) <= 6  # within main's budget: five, then the scan's one
        assert old.active is False and old.superseded_by == detail.id
    else:
        desks = [f"The office has desk number {i}." for i in (21, 20, 19, 18, 17)]
        assert judged == [*desks, desks[0]]  # main: the nearest five, then the scan's nearest one
        assert old.active and old.superseded_by is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_naming_a_day_many_rows_share_replaces_nothing(heart, monkeypatch, switch):
    """Codex item 2: 25 same-subject rows start on the day the correction names, and the judge calls every pair a
    valid CORRECTION. Which row is meant is ambiguous: none is replaced, the correction is flagged, and the
    classifier is called no more than main's budget (the nearest five, then the scan's one)."""
    from nous.heart.facts import _SUBJECT_SUPERSESSION_CANDIDATES

    agent = heart.facts.agent_id
    verdict = {**CORRECTED, "corrected_claim": "2026-01-15", "corrected_to": "2026-01-12"}
    cls = _setup(heart, monkeypatch, s=False, switch=switch, verdict=verdict)
    async with heart.db.session() as s:
        rows = [
            Fact(
                agent_id=agent,
                content=f"The office moved to Quito on 2026-01-15 (record {i}).",
                subject="office location",
                embedding=_axis(0.86 + 0.003 * i, 20 + i),
                learned_at=datetime(2026, 11, 1, tzinfo=UTC),
                active=True,
                category="technical",
                valid_from=D(2026, 1, 15),
            )
            for i in range(25)
        ]
        s.add_all(rows)
        await s.commit()
        ids = [r.id for r in rows]
    detail = await heart.learn(
        FactInput(
            content=CROWD_CORRECTION, subject="office location", source="episode_summarizer", valid_from=D(2026, 1, 12)
        ),
        precomputed_embedding=_axis(1.0, 1),
    )
    assert cls.await_count <= _SUBJECT_SUPERSESSION_CANDIDATES + 1
    async with heart.db.session() as session:
        kept = [await _row(session, i) for i in ids]
        new = await _row(session, detail.id)
    assert all(r.active and r.superseded_by is None for r in kept)
    if switch:
        assert new.active and new.contradiction_of in ids


# Keyed sweep, switch on, S off: a judged move both keep is recorded and not judged again while it holds.


async def _kept_pair(heart, monkeypatch, *, s: bool = False, flags: dict = EXACT, verdict: dict = UPDATE_NEW):
    from datetime import UTC, datetime

    _flags(heart, s=s, **flags)
    cls = _classifier(monkeypatch, heart, verdict)
    budget = MagicMock(return_value=True)
    monkeypatch.setattr(heart.facts, "_key_budget_ok", budget)
    agent = heart.facts.agent_id
    old = await _stored(heart, agent, QUITO, datetime(2026, 11, 1, tzinfo=UTC), valid_from=D(2026, 1, 15))
    new = await _stored(heart, agent, BOGOTA, datetime(2026, 11, 2, tzinfo=UTC), valid_from=D(2026, 7, 1))
    return cls, budget, old, new


async def _sweep(heart) -> list[bool]:
    pairs = await heart.facts.find_key_conflict_pairs(limit=10)
    return [await heart.facts.resolve_key_conflict_pair(p["id1"], p["id2"], p["c1"], p["c2"]) for p in pairs]


async def _kept_records(heart) -> int:
    from sqlalchemy import text

    q = "SELECT count(*) FROM nous_system.events WHERE agent_id = :a AND event_type = 'key_sweep_keep_both'"
    async with heart.db.session() as s:
        return (await s.execute(text(q), {"a": heart.facts.agent_id})).scalar_one()


async def _edit(heart, fact_id, **cols) -> None:
    async with heart.db.session() as s:
        row = await s.get(Fact, fact_id)
        for k, v in cols.items():
            setattr(row, k, v)
        await s.commit()


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["text", "date", "s"])
@pytest.mark.usefixtures("own_agent")
async def test_a_kept_move_is_not_judged_again_until_it_changes(heart, monkeypatch, change):
    cls, budget, old, new = await _kept_pair(heart, monkeypatch)
    assert await _sweep(heart) == [False]
    assert (cls.await_count, budget.call_count, await _kept_records(heart)) == (1, 1, 1)
    assert await _sweep(heart) == [False]  # the pair is still read, but costs no call and no budget
    assert (cls.await_count, budget.call_count) == (1, 1)
    async with heart.db.session() as s:
        o, n = await s.get(Fact, old.id), await s.get(Fact, new.id)
    assert o.active and n.active and o.valid_to is None and n.valid_to is None
    if change == "text":
        await _edit(heart, old.id, content="The office moved to Quito, Ecuador, on 2026-01-15.")
    elif change == "date":
        await _edit(heart, new.id, valid_from=D(2026, 7, 2))
    else:
        _flags(heart, s=True, **EXACT)
    await _sweep(heart)
    assert cls.await_count == 2  # eligible again


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_flagged_contradiction_is_not_judged_again_until_it_changes(heart, monkeypatch):
    """Switch on, S off: a confident CONTRADICTION between two starts keeps both, flagged, and is cached like a
    kept move."""
    verdict = {**CONTRADICTION, "confidence": 0.99}
    cls, budget, old, new = await _kept_pair(heart, monkeypatch, verdict=verdict)
    assert await _sweep(heart) == [False]
    assert (cls.await_count, budget.call_count, await _kept_records(heart)) == (1, 1, 1)
    async with heart.db.session() as s:
        o, n = await s.get(Fact, old.id), await s.get(Fact, new.id)
    assert o.active and n.active and n.contradiction_of == o.id
    assert await _sweep(heart) == [False]
    assert (cls.await_count, budget.call_count) == (1, 1)  # zero classifier calls on the second sweep
    await _edit(heart, new.id, content="The office moved to Bogota, Colombia, on 2026-07-01.")
    await _sweep(heart)
    assert cls.await_count == 2  # eligible again


@pytest.mark.postgres_only
@pytest.mark.parametrize("failure", ["error", "budget"])
@pytest.mark.usefixtures("own_agent")
async def test_an_error_or_a_budget_deferral_is_not_recorded(heart, monkeypatch, failure):
    cls, budget, _old, _new = await _kept_pair(heart, monkeypatch)
    if failure == "error":
        cls.side_effect = [None, UPDATE_NEW, UPDATE_NEW]
    else:
        budget.side_effect = [False, True, True]
    assert await _sweep(heart) == [False]
    assert (cls.await_count, await _kept_records(heart)) == (int(failure == "error"), 0)
    await _sweep(heart)  # judged again, now kept and recorded
    calls = cls.await_count
    assert await _kept_records(heart) == 1
    await _sweep(heart)
    assert cls.await_count == calls


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_stale_page_text_is_neither_judged_nor_recorded(heart, monkeypatch):
    cls, budget, old, _new = await _kept_pair(heart, monkeypatch)
    (p,) = await heart.facts.find_key_conflict_pairs(limit=10)
    await _edit(heart, old.id, content="The office moved to Quito, Ecuador, on 2026-01-15.")
    assert await heart.facts.resolve_key_conflict_pair(p["id1"], p["id2"], p["c1"], p["c2"]) is False
    assert (cls.await_count, budget.call_count, await _kept_records(heart)) == (0, 0, 0)


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_kept_move_record_is_ignored_with_the_switch_off(heart, monkeypatch):
    """Recorded under the switch, then rolled back: S off, main's sweep judges the pair and supersedes the move."""
    cls, _budget, old, new = await _kept_pair(heart, monkeypatch)
    await _sweep(heart)
    assert (cls.await_count, await _kept_records(heart)) == (1, 1)
    _flags(heart, s=False, **MAIN)
    assert await _sweep(heart) == [True]
    assert cls.await_count == 2
    async with heart.db.session() as s:
        o = await s.get(Fact, old.id)
    assert o.active is False and o.superseded_by == new.id


# Codex #1070 "before activation": a point correction deferred to sleep (budget spent at write) is recovered there.

# sha256 of main's (facf4e15) keyed-sweep SQL, first page and later pages: the switch-off text must not change.
_MAIN_SWEEP_SQL_SHA = {
    False: "39c922ce058936fabdbb1bdcb216cbca48c3b001141b04913547ef47aaf141df",
    True: "393201d03f79bd9974145f6d7d16328c8f0fc491f4799eb201e7fa3941512d5f",
}
_POINT_SQL = "AND (f1.valid_to IS NOT DISTINCT FROM f1.valid_from)"


@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("switch", [False, True], ids=["switch_off", "switch_on"])
@pytest.mark.parametrize("paged", [False, True], ids=["first_page", "later_page"])
async def test_the_keyed_sweep_sql_changes_only_with_the_switch_on(switch, s, paged):
    import hashlib

    from nous.heart import facts as F

    fm = F.FactManager.__new__(F.FactManager)
    fm.agent_id = "a"
    fm._settings = SimpleNamespace(**(EXACT if switch else MAIN), temporal_supersession_enabled=s)
    session = MagicMock(execute=AsyncMock(return_value=MagicMock(fetchall=list)))
    await fm.find_key_conflict_pairs(limit=3, session=session, after=(1, 2, 3, 4) if paged else None)
    sql, params = session.execute.await_args.args
    assert params["temporal"] is s
    if switch:
        assert str(sql).count(_POINT_SQL) == 1
    else:
        assert hashlib.sha256(str(sql).encode()).hexdigest() == _MAIN_SWEEP_SQL_SHA[paged]


POINT_DAY = D(2026, 1, 15)


async def _tim_row(heart, content: str, learned: datetime, attribute: str = "residence", **cols) -> Fact:
    async with heart.db.session() as s:
        row = Fact(
            **{"id": uuid4(), **cols},
            agent_id=heart.facts.agent_id,
            content=content,
            subject_key="tim",
            attribute_key=attribute,
            learned_at=learned,
            active=True,
        )
        s.add(row)
        await s.commit()
        return row


async def _deferred_point(heart, monkeypatch, *, s: bool, verdict: dict, second: str, start: date, point: bool = False):
    """A keyed point (as the write path stores one) and a later keyed row, both left active by a write whose budget
    was spent, behind an earlier undated pair on another slot, so a one-pair page finds them on the later page.
    ``point``: the second row is a one-day event too. Budget spent; returns (classifier, budget, old, new)."""
    _flags(heart, s=s, **EXACT)
    cls = AsyncMock(side_effect=lambda c1, c2: verdict if c1 == QUITO else UNRELATED)
    monkeypatch.setattr(heart.facts, "_classify_fact_pair", cls)
    budget = MagicMock(return_value=False)
    monkeypatch.setattr(heart.facts, "_key_budget_ok", budget)
    await _tim_row(heart, "Tim works at Acme.", datetime(2026, 10, 1, tzinfo=UTC), "job")
    await _tim_row(heart, "Tim works at Initech.", datetime(2026, 10, 2, tzinfo=UTC), "job")
    old = await _tim_row(
        heart, QUITO, datetime(2026, 11, 1, tzinfo=UTC), event_date=POINT_DAY, valid_from=POINT_DAY, valid_to=POINT_DAY
    )
    dates = {"valid_from": start, "valid_to": start} if point else {"valid_from": start}
    new = await _tim_row(heart, second, datetime(2026, 11, 2, tzinfo=UTC), **dates)
    return cls, budget, old, new


async def _paged_sweep(heart) -> list[bool]:
    """The sleep phase's paging, one pair a page, so every page after the first is read with a cursor."""
    out, after = [], None
    while page := await heart.facts.find_key_conflict_pairs(limit=1, after=after):
        p = page[0]
        out.append(await heart.facts.resolve_key_conflict_pair(p["id1"], p["id2"], p["c1"], p["c2"]))
        after = (p["ts1"], p["id1"], p["ts2"], p["id2"])
    return out


def _point_calls(cls) -> int:
    return sum(c.args[0] == QUITO for c in cls.await_args_list)


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("start", ["2026-01-10", "2026-01-20"], ids=["state_holds_the_point", "codex_1070_after"])
@pytest.mark.usefixtures("own_agent")
async def test_a_deferred_point_correction_is_replaced_when_the_budget_returns(heart, monkeypatch, s, start):
    verdict = {**CORRECTED, "corrected_claim": "2026-01-15", "corrected_to": start}
    text = POINT_CORRECTION.replace("2026-01-10", start)
    cls, budget, old, new = await _deferred_point(
        heart, monkeypatch, s=s, verdict=verdict, second=text, start=D.fromisoformat(start)
    )
    assert await _paged_sweep(heart) == [False, False]  # budget spent: both pairs read, none judged or recorded
    assert (cls.await_count, await _kept_records(heart)) == (0, 0)
    budget.return_value = True
    assert await _paged_sweep(heart) == [False, True]  # the point pair, on the later page, is replaced
    assert _point_calls(cls) == 1
    async with heart.db.session() as session:
        o, n = await session.get(Fact, old.id), await session.get(Fact, new.id)
    assert o.active is False and o.superseded_by == n.id and (o.valid_from, o.valid_to) == (POINT_DAY, POINT_DAY)
    assert n.active and n.superseded_by is None and (n.valid_from, n.valid_to) == (D.fromisoformat(start), None)
    assert await _paged_sweep(heart) == [False]  # a second sweep: the replaced point is gone, nothing judged again
    assert _point_calls(cls) == 1


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.usefixtures("own_agent")
async def test_a_point_correction_written_without_budget_is_replaced_in_sleep(heart, monkeypatch, s):
    """Codex's case end to end: the keyed write defers (budget spent), the sleep sweep replaces once."""
    start = "2026-01-20"
    verdict = {**CORRECTED, "corrected_claim": "2026-01-15", "corrected_to": start}
    cls = _setup(heart, monkeypatch, s=s, keys=True, verdict=verdict)
    budget = MagicMock(return_value=False)
    monkeypatch.setattr(heart.facts, "_key_budget_ok", budget)
    text = POINT_CORRECTION.replace("2026-01-10", start)
    old, new = await _pair(heart, (QUITO, "2026-01-15"), (text, start), True, point=True)
    assert old.active and new.active and cls.await_count == 0  # deferred to sleep
    budget.return_value = True
    assert await _sweep(heart) == [True]
    assert await _sweep(heart) == [] and cls.await_count == 1
    async with heart.db.session() as session:
        o, n = await session.get(Fact, old.id), await session.get(Fact, new.id)
    assert o.active is False and o.superseded_by == n.id and n.active and n.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize(
    "verdict",
    [
        {**CORRECTED, "corrected_claim": "2026-01-15", "corrected_to": "2026-01-20", "confidence": 0.7},
        UPDATE_NEW,
        {**CONTRADICTION, "confidence": 0.99},
        {"relation": "REFINEMENT", "current_fact": "new", "confidence": 0.9},
        UNRELATED,
    ],
    ids=["unsure_correction", "update", "contradiction", "refinement", "unrelated"],
)
@pytest.mark.usefixtures("own_agent")
async def test_a_deferred_point_and_a_state_are_kept_on_any_other_verdict(heart, monkeypatch, s, verdict):
    from sqlalchemy import text

    text_20 = POINT_CORRECTION.replace("2026-01-10", "2026-01-20")
    cls, budget, old, new = await _deferred_point(
        heart, monkeypatch, s=s, verdict=verdict, second=text_20, start=D(2026, 1, 20)
    )
    budget.return_value = True
    assert await _paged_sweep(heart) == [False, False]
    assert (_point_calls(cls), await _kept_records(heart)) == (1, 1)
    async with heart.db.session() as session:
        o, n = await session.get(Fact, old.id), await session.get(Fact, new.id)
        edges = (
            await session.execute(
                text("SELECT count(*) FROM brain.graph_edges WHERE agent_id = :a"), {"a": heart.facts.agent_id}
            )
        ).scalar_one()
    assert o.active and o.superseded_by is None and (o.valid_from, o.valid_to) == (POINT_DAY, POINT_DAY)
    assert n.active and n.superseded_by is None and n.valid_to is None
    if verdict["relation"] == "CORRECTION":  # refused: kept and flagged, as on the write path
        assert n.contradiction_of == o.id
    else:
        assert n.contradiction_of is None and edges == 0  # no refines edge, no flag
    assert await _paged_sweep(heart) == [False, False]  # a second sweep: read again, not judged again
    assert _point_calls(cls) == 1


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize(
    ("second", "point", "event_date"),
    [
        ("Tim was in Quito on 2026-01-20, not January 15.", True, True),  # two events on two days (F075)
        ("Tim was in Quito on 2026-01-20, not January 15.", True, False),  # the same, dated by interval only
        ("The office has been in Quito since 2026-01-20.", False, False),  # a state that never names the day
    ],
    ids=["distinct_events", "distinct_points", "state_not_naming_the_day"],
)
@pytest.mark.usefixtures("own_agent")
async def test_a_deferred_point_beside_another_event_is_never_judged(heart, monkeypatch, s, second, point, event_date):
    verdict = {**CORRECTED, "corrected_claim": "2026-01-15", "corrected_to": "2026-01-20"}
    cls, budget, old, new = await _deferred_point(
        heart, monkeypatch, s=s, verdict=verdict, second=second, start=D(2026, 1, 20), point=point
    )
    if event_date:
        await _edit(heart, new.id, event_date=D(2026, 1, 20))
    budget.return_value = True
    await _paged_sweep(heart)
    assert (_point_calls(cls), await _kept_records(heart)) == (0, 0)
    async with heart.db.session() as session:
        o, n = await session.get(Fact, old.id), await session.get(Fact, new.id)
    assert o.active and o.superseded_by is None and n.active and n.contradiction_of is None


# W6 (Codex release review 2026-12-13): a correction is bound to the old claim, and is marked, not inferred.


def _fact(content: str, start: date, slot: tuple[str, str] | None = None, subject: str = "office") -> SimpleNamespace:
    keys = slot or (None, None)
    return SimpleNamespace(
        content=content,
        subject=subject,
        subject_key=keys[0],
        attribute_key=keys[1],
        valid_from=start,
        valid_to=None,
        event_date=None,
    )


TWO_MOVES = "The office moved to Lima on April 1 and then to Quito on July 1, not by train."
LIMA_2025 = "The user has been based in Lima since 2025-06-09."


@pytest.mark.parametrize(
    ("old", "new", "claim", "expected"),
    [
        # positive controls: the retraction is bound to the old day or value
        ((JUNE_9, D(2026, 6, 9)), (JUNE_2, D(2026, 6, 2)), None, True),
        ((JUNE_9, D(2026, 6, 9)), ("In Lima since 2026-06-02, not on 2026-06-09.", D(2026, 6, 2)), None, True),
        ((JUNE_9, D(2026, 6, 9)), ("In Lima since June 2 instead of 9 June.", D(2026, 6, 2)), None, True),
        ((JUNE_9, D(2026, 6, 9)), ("Actually it was June 2, not the 9th of June.", D(2026, 6, 2)), None, True),
        ((LIMA_2025, D(2025, 6, 9)), ("Correction: since June 2, 2026, not June 9, 2025.", D(2026, 6, 2)), None, True),
        (("The office is in Lima.", None), ("Correction: the office is in Quito, not Lima.", None), "value", True),
        ((JUNE_9, D(2026, 6, 9)), (CORRECTED_FROM, D(2026, 6, 2)), None, True),
        ((JUNE_9, D(2026, 6, 9)), (CORRECTED_FROM_EARLIER, D(2026, 6, 2)), None, True),
        (("The office is in Lima.", None), ("The office is in Quito (corrected from Lima).", None), "value", True),
        # Codex: an unrelated "not" binds nothing
        ((JUNE_9, D(2026, 6, 9)), (CORRECTED_FROM_OTHER, D(2026, 6, 2)), None, False),
        ((JUNE_9, D(2026, 6, 9)), (CORRECTED_FROM_MILESTONE, D(2026, 6, 2)), None, False),
        (("The office is in Lima.", None), ("The office is in Quito (corrected from Cusco).", None), "value", False),
        # an undated old row never matches the old day (Codex round 7: no NULL as a match)
        (("The user is based in Lima.", None), (CORRECTED_FROM, D(2026, 6, 2)), ("2026-06-09", "2026-06-02"), False),
        ((LIMA, D(2026, 4, 1)), (TWO_MOVES, D(2026, 7, 1)), ("2026-04-01", "2026-07-01"), False),
        ((JUNE_9, D(2026, 6, 9)), ("Correction: since 2026-06-02, June 9 was not right.", D(2026, 6, 2)), None, False),
        ((JUNE_9, D(2026, 6, 9)), ("Not since June 2, but since June 9 it was Lima.", D(2026, 6, 2)), None, False),
        (("The office is in Lima.", None), ("Correction: Quito, not by train, Lima.", None), "value", False),
        # Codex: the two written years swapped
        ((LIMA_2025, D(2025, 6, 9)), ("Correction: since June 2, 2025, not June 9, 2026.", D(2026, 6, 2)), None, False),
        ((LIMA_2025, D(2025, 6, 9)), ("Correction: since June 2, not June 9, 2026.", D(2026, 6, 2)), None, False),
        ((LIMA_2025, D(2025, 6, 9)), ("Correction: since June 2, 2025, not June 9.", D(2026, 6, 2)), None, False),
    ],
    ids=[
        *("bound_not", "not_on_iso", "instead_of", "actually_not_the", "years_matched", "value_bound"),
        *("corrected_from_day", "corrected_from_earlier", "corrected_from_value"),
        *("corrected_from_other_day", "corrected_from_milestone", "corrected_from_other_value", "undated_old"),
        *("unrelated_not", "not_after_day", "not_before_new_day", "value_unbound"),
        *("years_swapped", "old_day_wrong_year", "new_day_wrong_year"),
    ],
)
def test_a_correction_retracts_the_old_claim_itself(old, new, claim, expected):
    if claim == "value":
        claim = ("lima", "quito")
    elif claim is None:
        claim = (old[1].isoformat(), new[1].isoformat())
    verdict = {**CORRECTED, "confidence": 0.99, "corrected_claim": claim[0], "corrected_to": claim[1]}
    old_row, new_row = _fact(old[0], old[1]), _fact(new[0], new[1])
    assert FactManager._correction_ok(verdict, old_row, new_row) is expected


@pytest.mark.parametrize(
    ("old_slot", "new_slot", "expected"),
    [
        (("office", "opening"), ("office", "hiring"), False),  # Codex: a shared subject overrode two keys
        (("office", "opening"), ("office", "opening"), True),
        (("office", "opening"), None, True),  # one row unkeyed: the shared subject decides
    ],
    ids=["two_keys", "one_slot", "one_unkeyed"],
)
def test_a_shared_subject_never_corrects_across_two_full_keys(old_slot, new_slot, expected):
    verdict = {**CORRECTED, "confidence": 0.99}
    old_row, new_row = _fact(JUNE_9, D(2026, 6, 9), old_slot), _fact(JUNE_2, D(2026, 6, 2), new_slot)
    assert FactManager._correction_ok(verdict, old_row, new_row) is expected


async def _learn_as(heart, content: str, start: str, sim: float, slot: tuple[str, str] | None, subject: str):
    keys = {"subject_key": slot[0], "attribute_key": slot[1]} if slot else {}
    detail = await heart.learn(
        FactInput(content=content, subject=subject, source="episode_summarizer", valid_from=start, **keys),
        precomputed_embedding=_vec(sim),
    )
    return detail.id


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize(
    ("first", "second", "claim", "slots"),
    [
        (
            ("The office opening has been planned since 2026-06-09.", "2026-06-09"),
            ("Correction: the office hiring has been planned since 2026-06-02, not June 9.", "2026-06-02"),
            ("2026-06-09", "2026-06-02"),
            (("office", "opening"), ("office", "hiring")),
        ),
        ((LIMA, "2026-04-01"), (TWO_MOVES, "2026-07-01"), ("2026-04-01", "2026-07-01"), (None, None)),
        (
            (LIMA_2025, "2025-06-09"),
            ("Correction: the user has been based in Lima since June 2, 2025, not June 9, 2026.", "2026-06-02"),
            ("2025-06-09", "2026-06-02"),
            (None, None),
        ),
    ],
    ids=["conflicting_keys", "unrelated_not", "years_swapped"],
)
@pytest.mark.usefixtures("own_agent")
async def test_codex_false_corrections_keep_both(heart, monkeypatch, first, second, claim, slots, s):
    """Codex's three counterexamples through ``learn`` at cosine 0.90, a 0.99 CORRECTION with current_fact=new:
    the old row is never retired."""
    verdict = {**CORRECTED, "confidence": 0.99, "corrected_claim": claim[0], "corrected_to": claim[1]}
    cls = _setup(heart, monkeypatch, s=s, keys=slots[0] is not None, verdict=verdict)
    a = await _learn_as(heart, *first, 1.0, slots[0], "office location")
    b = await _learn_as(heart, *second, 0.9, slots[1], "office location")
    assert a != b and cls.await_count >= 1
    async with heart.db.session() as session:
        old, new = await _row(session, a), await _row(session, b)
    assert old.active and old.superseded_by is None
    assert new.active and new.superseded_by is None


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_years_matched_to_their_own_days_still_replace(heart, monkeypatch):
    """Positive control for the swapped years: the same pair, each year beside its own day, replaces."""
    verdict = {**CORRECTED, "confidence": 0.99, "corrected_claim": "2025-06-09", "corrected_to": "2026-06-02"}
    _setup(heart, monkeypatch, s=True, verdict=verdict)
    a = await _learn_as(heart, LIMA_2025, "2025-06-09", 1.0, None, "office location")
    text = "Correction: the user has been based in Lima since June 2, 2026, not June 9, 2025."
    b = await _learn_as(heart, text, "2026-06-02", 0.9, None, "office location")
    async with heart.db.session() as session:
        old, new = await _row(session, a), await _row(session, b)
    assert old.active is False and old.superseded_by == b and old.valid_to is None
    assert new.active


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_close_false_without_the_marker_is_not_a_correction(heart, monkeypatch):
    """Switch on, S off: an earlier start does not displace a dated row. Only ``corrected=True`` does; ``close=False``
    alone no longer counts as a correction."""
    _flags(heart, s=False, **EXACT)
    agent = heart.facts.agent_id
    old = await _stored(heart, agent, QUITO, datetime(2026, 11, 1, tzinfo=UTC), valid_from=D(2026, 1, 15))
    new = await _stored(heart, agent, QUITO_SINCE_10, datetime(2026, 11, 2, tzinfo=UTC), valid_from=D(2026, 1, 10))
    async with heart.db.session() as s:
        assert await heart.facts.apply_supersession(new.id, old.id, s, close=False) is False
        assert await heart.facts.apply_supersession(new.id, old.id, s, close=False, corrected=True) is True
        await s.commit()
    async with heart.db.session() as s:
        o = await s.get(Fact, old.id)
    assert o.active is False and o.superseded_by == new.id and o.valid_to is None


NAN_MOVE = {**UPDATE_NEW, "confidence": float("nan")}


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.usefixtures("own_agent")
async def test_a_nan_verdict_on_two_starts_changes_no_interval_on_write(heart, monkeypatch, keys):
    """S on, an UPDATE at NaN confidence: the subject path (keys off) and the keyed path (keys on) keep both open."""
    _setup(heart, monkeypatch, s=True, keys=keys, verdict=NAN_MOVE)
    old, new = await _pair(heart, (QUITO, "2026-01-15"), (BOGOTA, "2026-07-01"), keys)
    assert old.active and old.superseded_by is None and old.valid_to is None
    assert new.active and new.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_nan_verdict_on_two_starts_changes_no_interval_in_the_sweep(heart, monkeypatch):
    cls, _budget, old, new = await _kept_pair(heart, monkeypatch, s=True, verdict=NAN_MOVE)
    assert await _sweep(heart) == [False]
    assert cls.await_count == 1
    async with heart.db.session() as s:
        o, n = await s.get(Fact, old.id), await s.get(Fact, new.id)
    assert o.active and o.valid_to is None and n.active and n.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("s", "verdict", "recorded"),
    [
        (True, {**CONTRADICTION, "confidence": 0.99}, 1),
        (False, {**CORRECTED, "confidence": 0.99}, 1),  # names June 9, neither row's start: refused
        (True, {**CORRECTED, "confidence": 0.99}, 1),
        (True, UPDATE_NEW, 0),  # a move under S: closed, so the sweep's SQL leaves the pair out
    ],
    ids=["s_on_contradiction", "refused_correction_s_off", "refused_correction_s_on", "s_on_move"],
)
@pytest.mark.usefixtures("own_agent")
async def test_a_judged_pair_both_keep_is_judged_once_over_two_sweeps(heart, monkeypatch, s, verdict, recorded):
    cls, budget, old, new = await _kept_pair(heart, monkeypatch, s=s, verdict=verdict)
    assert await _sweep(heart) == [False]
    await _sweep(heart)
    assert (cls.await_count, budget.call_count, await _kept_records(heart)) == (1, 1, recorded)
    async with heart.db.session() as s_:
        o, n = await s_.get(Fact, old.id), await s_.get(Fact, new.id)
    assert o.active and n.active


# Codex before activation (W-PHASE2-FOLLOWUP-REVIEW-ANSWERS 2026-12-13), switch on, S on, R2 off.
JAN_QUITO = "The office moved to Quito on 2026-01-01."
APR_LIMA = "The office moved to Lima on 2026-04-01."
JUL_BOGOTA = "The office moved to Bogota on 2026-07-01."
OCT_ROME = "The office moved to Rome on 2026-10-01."


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    "sims",
    [(1.0, 0.93, 0.995, 0.999), (1.0, 0.93, 0.995, 0.996), (0.93, 0.95, 1.0, 0.999)],
    ids=["predecessor_nearest", "successor_nearest", "codex_1070_far_neighbours"],
)
async def test_a_middle_move_closes_at_its_nearest_dated_neighbours(heart, session, monkeypatch, sims, caplog):
    """Codex item 1: Quito Jan 1 (s=1), Bogota Jul 1 (.93), Rome Oct 1 (.995), then Lima Apr 1, subject "unknown",
    UPDATE at .99. At .999 Quito is nearest and Rome (by cosine) was judged as Lima's successor: Lima ended Sep 30.
    At .996 Rome is nearest, so Lima was judged against Rome first. Either way Lima ends Jun 30.
    Codex #1070 (nearest temporal successor): Rome nearest by far and Bogota nearer than Quito by cosine, so the
    cosine pick on each side is the wrong row on both; the timeline neighbours, Quito and Bogota, are resolved."""
    cls = _setup(heart, monkeypatch, s=True, verdict={**UPDATE_NEW, "confidence": 0.99})
    caplog.set_level("INFO", logger="nous.heart.facts")
    ids = {}
    for content, start, sim in zip(
        (JAN_QUITO, JUL_BOGOTA, OCT_ROME, APR_LIMA),
        (date(2026, 1, 1), date(2026, 7, 1), date(2026, 10, 1), date(2026, 4, 1)),
        sims,
        strict=True,
    ):
        detail = await heart.learn(
            FactInput(content=content, subject="unknown", source="user_stated", valid_from=start),
            session=session,
            precomputed_embedding=_vec(sim),
        )
        ids[content] = detail.id
    await session.flush()
    ends = {JAN_QUITO: date(2026, 3, 31), APR_LIMA: date(2026, 6, 30), JUL_BOGOTA: date(2026, 9, 30), OCT_ROME: None}
    for content, end in ends.items():
        row = await _row(session, ids[content])
        assert row.active and row.superseded_by is None and row.valid_to == end, content
    assert cls.await_count == 4  # one judgment per earlier move, two for Lima: the budget does not grow
    lines = [m for m in caplog.messages if m.startswith("F027 classifier verdict")]
    assert len(lines) == 4 and all("path=scan relation=UPDATE" in m and "action=kept_both" in m for m in lines)


INVALID_MOVE = {**UPDATE_NEW, "confidence": 1.2}  # out of the schema's [0, 1]


@pytest.mark.postgres_only
@pytest.mark.parametrize("subject", ["office location", "unknown"], ids=["subject_path", "scan"])
@pytest.mark.parametrize("keys", [False, True], ids=["unkeyed", "keyed"])
@pytest.mark.usefixtures("own_agent")
async def test_an_out_of_schema_confidence_changes_nothing_on_write(heart, monkeypatch, keys, subject):
    """Codex item 4: an UPDATE at 1.2 with current_fact=new was refused by ``_unsure`` and then acted on by the
    plain ``conf >= 0.8`` fallback, retiring the earlier same-key state. Invalid, it is never acted on."""
    _setup(heart, monkeypatch, s=True, verdict=INVALID_MOVE)
    slot = ("office", "location") if keys else None
    a = await _learn_as(heart, QUITO, "2026-01-15", 1.0, slot, subject)
    b = await _learn_as(heart, BOGOTA, "2026-07-01", 0.97, slot, subject)
    async with heart.db.session() as session:
        old, new = await _row(session, a), await _row(session, b)
    assert old.active and old.superseded_by is None and old.valid_to is None
    assert new.active and new.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
@pytest.mark.usefixtures("own_agent")
async def test_an_out_of_schema_confidence_in_the_judged_band(heart, monkeypatch, switch):
    """Codex item 4, the band checks: two undated facts at 0.90 with dedup at 0.85 and an UPDATE at 1.2. Switch
    on, nothing is retired; off, main supersedes the old fact."""
    _setup(heart, monkeypatch, s=True, verdict=INVALID_MOVE, switch=switch)
    _flags(heart, s=True, r2=False, fact_native_cosine_threshold=0.85, **(EXACT if switch else MAIN))
    monkeypatch.setattr(heart.facts, "_band_budget_ok", lambda: True)
    a = await _learn(heart, None, "The head office is located in the city of Quito.", 1.0)
    b = await _learn(heart, None, "The head office is located in the city of Bogota.", 0.9)
    async with heart.db.session() as session:
        old, new = await _row(session, a), await _row(session, b)
    assert b != a  # switch on, the malformed reply keeps the second claim as its own row (round 2)
    assert new.active and old.active is switch


QUITO_APR = "The office moved to Quito on 2026-04-01."
LIMA_APR = "The office moved to Lima on 2026-04-01."


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        # Codex item 3: the retracted day sits in another clause, about something else
        (QUITO_APR, ("The office moved to Quito on July 1. Repairs did not start until April 1.", 7, 1), False),
        (QUITO_APR, ("Repairs did not start until April 1 but the office moved to Quito on July 1.", 7, 1), False),
        (QUITO_APR, ("The office moved to Quito. Repairs started July 1, not April 1.", 7, 1), False),
        (QUITO_APR, ("The office moved to Quito, and repairs started July 1, not April 1.", 7, 1), False),
        (QUITO_APR, ("Correction: the office moved to Quito on July 1, not April 1.", 7, 1), True),
        # Codex item 3: no replacement day is written at all
        (LIMA_APR, ("The office moved to Lima, not April 1, but the date is unknown.", 7, 1), False),
        # Codex item 3: the same day in two years, each year beside its own row's day
        (QUITO_APR, ("The office moved to Quito on April 1, 2027, not April 1, 2026.", 4, 1, 2027), True),
        (QUITO_APR, ("The office moved to Quito on April 1, 2026, not April 1, 2027.", 4, 1, 2027), False),
        (QUITO_APR, ("The office moved to Quito on April 1, not April 1, 2026.", 4, 1, 2027), False),
    ],
    ids=[
        *("other_clause", "other_clause_but", "claim_in_other_sentence", "claim_before_and", "bound"),
        *("no_new_day",),
        *("same_day_new_year", "same_day_years_swapped", "same_day_no_new_year"),
    ],
)
def test_a_correction_binds_both_days_to_the_claim(old, new, expected):
    text, *ymd = new
    start = D(2026, ymd[0], ymd[1]) if len(ymd) == 2 else D(ymd[2], ymd[0], ymd[1])
    verdict = {**CORRECTED, "confidence": 0.99, "corrected_claim": "2026-04-01", "corrected_to": start.isoformat()}
    assert FactManager._correction_ok(verdict, _fact(old, D(2026, 4, 1)), _fact(text, start)) is expected


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("first", "second", "start", "replaced"),
    [
        (QUITO_APR, "The office moved to Quito on July 1. Repairs did not start until April 1.", "2026-07-01", False),
        (LIMA_APR, "The office moved to Lima, not April 1, but the date is unknown.", "2026-07-01", False),
        (QUITO_APR, "The office moved to Quito on April 1, 2027, not April 1, 2026.", "2027-04-01", True),
    ],
    ids=["other_clause", "no_new_day", "same_day_new_year"],
)
@pytest.mark.usefixtures("own_agent")
async def test_codex_corrections_through_learn(heart, monkeypatch, first, second, start, replaced):
    """Codex item 3 at cosine 0.90, a 0.99 CORRECTION from Apr 1 with current_fact=new, S on."""
    verdict = {**CORRECTED, "confidence": 0.99, "corrected_claim": "2026-04-01", "corrected_to": start}
    _setup(heart, monkeypatch, s=True, verdict=verdict)
    a = await _learn_as(heart, first, "2026-04-01", 1.0, None, "office location")
    b = await _learn_as(heart, second, start, 0.9, None, "office location")
    async with heart.db.session() as session:
        old, new = await _row(session, a), await _row(session, b)
    assert (old.active is False and old.superseded_by == b) is replaced
    assert new.active


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [False, True], ids=["switch_off", "switch_on"])
@pytest.mark.usefixtures("own_agent")
async def test_a_refused_subject_update_logs_as_on_main_with_the_switch_off(heart, monkeypatch, caplog, switch):
    """Merge review: an UPDATE that falls through to the shared supersede, refused by apply_supersession under S.
    Switch off, main's one line (logged before the call, so it says superseded); on, the real action."""
    _setup(heart, monkeypatch, s=True, switch=switch)
    monkeypatch.setattr(heart.facts, "apply_supersession", AsyncMock(return_value=False))
    caplog.set_level("INFO", logger="nous.heart.facts")
    await _learn(heart, None, "The head office is located in the city of Quito.", 1.0)
    await _learn(heart, None, "The head office is located in the city of Bogota.", 0.9)
    lines = [m for m in caplog.messages if m.startswith("F027 classifier verdict: path=same_subject")]
    action = "kept_both" if switch else "superseded"
    assert lines == [
        f"F027 classifier verdict: path=same_subject relation=UPDATE confidence=0.9 current_fact=new action={action}"
    ]


# Codex deferred-recovery review (2026-12-14): a point/span pair resolves the same whichever UUID sorts first, and
# a malformed verdict is a missing reply.

SPAN_20 = POINT_CORRECTION.replace("2026-01-10", "2026-01-20")
CORRECTED_20 = {**CORRECTED, "corrected_claim": "2026-01-15", "corrected_to": "2026-01-20"}
T0 = datetime(2026, 11, 1, tzinfo=UTC)


async def _point_and_span(heart, monkeypatch, *, s, point_low, verdict=CORRECTED_20, learned=(T0, T0), **said):
    """A keyed point (Jan 15) and a span naming its day, ids chosen so the point's UUID sorts first or last,
    behind an earlier pair on another slot (so a one-pair page reads them with a cursor). ``said``: per-row
    ``point``/``span`` columns. Returns (classifier, point, span)."""
    from nous.storage.models import Episode

    _flags(heart, s=s, **EXACT)
    cls = AsyncMock(side_effect=lambda c1, c2: verdict if QUITO in (c1, c2) else UNRELATED)
    monkeypatch.setattr(heart.facts, "_classify_fact_pair", cls)
    monkeypatch.setattr(heart.facts, "_key_budget_ok", MagicMock(return_value=True))
    episode = uuid4()
    async with heart.db.session() as ses:
        ses.add(Episode(id=episode, agent_id=heart.facts.agent_id, summary="tied point and span"))
        await ses.commit()
    await _tim_row(heart, "Tim works at Acme.", T0.replace(month=10), "job")
    await _tim_row(heart, "Tim works at Initech.", T0.replace(month=10, day=2), "job")
    low, high = sorted([uuid4(), uuid4()])
    ep = {"source_episode_id": episode}
    point = await _tim_row(
        heart,
        QUITO,
        learned[0],
        id=low if point_low else high,
        event_date=POINT_DAY,
        valid_from=POINT_DAY,
        valid_to=POINT_DAY,
        **ep,
        **said.get("point", {}),
    )
    span_id = high if point_low else low
    span_cols = {**ep, **said.get("span", {})}
    span = await _tim_row(heart, SPAN_20, learned[1], id=span_id, valid_from=D(2026, 1, 20), **span_cols)
    return cls, point, span


async def _state(heart, cls, point, span) -> tuple:
    async with heart.db.session() as ses:
        p, n = await ses.get(Fact, point.id), await ses.get(Fact, span.id)
    point_calls = sum(QUITO in c.args for c in cls.await_args_list)
    return (p.active, p.superseded_by, n.active, n.contradiction_of, p.confidence, n.confidence, point_calls)


@pytest.mark.postgres_only
@pytest.mark.parametrize("point_low", [True, False], ids=["point_uuid_first", "span_uuid_first"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize(
    ("case", "replaced"),
    [
        ("ordinals_point_first", True),  # one episode, equal learned_at, ordinals 1 and 2: the span said later
        ("ordinals_span_first", False),  # the point said later: no correction of it, never judged
        ("tie_without_ordinals", False),  # equal learned_at, no ordinal, no statement time: no reliable order
        ("backfill", None),  # span ingested first but said later: statement time (S on) or learned_at (S off)
    ],
)
@pytest.mark.usefixtures("own_agent")
async def test_a_point_and_its_correction_resolve_the_same_in_either_uuid_order(
    heart, monkeypatch, s, point_low, case, replaced
):
    from datetime import timedelta

    said: dict = {}
    learned = (T0, T0)
    if case == "ordinals_point_first":
        said = {"point": {"source_ordinal": 1}, "span": {"source_ordinal": 2}}
    elif case == "ordinals_span_first":
        said = {"point": {"source_ordinal": 2}, "span": {"source_ordinal": 1}}
    elif case == "backfill":
        learned = (T0 + timedelta(minutes=5), T0)
        said = {"point": {"mentioned_at": T0 - timedelta(days=2)}, "span": {"mentioned_at": T0 - timedelta(days=1)}}
        replaced = s  # S off orders by learned_at alone, which puts the point last: both stay, unjudged
    cls, point, span = await _point_and_span(heart, monkeypatch, s=s, point_low=point_low, learned=learned, **said)
    before = await _state(heart, cls, point, span)
    results = await _paged_sweep(heart)
    assert results == [False, replaced]
    if replaced:
        assert await _state(heart, cls, point, span) == (False, span.id, True, None, *before[4:6], 1)
        assert [c.args for c in cls.await_args_list if QUITO in c.args] == [(QUITO, SPAN_20)]  # point first
    else:  # unjudged, unflagged, unrecorded, no confidence lowered
        assert await _state(heart, cls, point, span) == before
        assert await _kept_records(heart) == 0
    assert await _paged_sweep(heart) == ([False] if replaced else [False, False])
    assert (await _state(heart, cls, point, span))[-1] == int(bool(replaced))  # never judged again


MALFORMED = [
    {**CORRECTED_20, "confidence": "bad"},
    {**CORRECTED_20, "confidence": float("nan")},
    {**CORRECTED_20, "confidence": 1.5},
    {**CORRECTED_20, "confidence": True},
    {**CORRECTED_20, "confidence": None},
    {**UPDATE_NEW, "confidence": "bad"},
    {**UPDATE_NEW, "confidence": float("inf")},
    {**CORRECTED_20, "relation": "MAYBE"},
    {**CORRECTED_20, "relation": ["CORRECTION"]},  # unhashable: must be malformed, not a TypeError
    {**CORRECTED_20, "relation": {"x": 1}},
]
MALFORMED_IDS = ["correction_bad", "correction_nan", "over_one", "bool", "none", "update_bad", "inf", "label", "label_list", "label_dict"]


@pytest.mark.postgres_only
@pytest.mark.parametrize("verdict", MALFORMED, ids=MALFORMED_IDS)
@pytest.mark.usefixtures("own_agent")
async def test_a_malformed_sweep_verdict_is_retried_and_never_recorded_or_penalised(
    heart, monkeypatch, caplog, verdict
):
    caplog.set_level("INFO", logger="nous.heart.facts")
    said = {"point": {"source_ordinal": 1}, "span": {"source_ordinal": 2}}
    cls, point, span = await _point_and_span(heart, monkeypatch, s=True, point_low=False, verdict=verdict, **said)
    before = await _state(heart, cls, point, span)
    assert await _paged_sweep(heart) == [False, False]
    assert await _state(heart, cls, point, span) == (*before[:-1], 1)  # judged once, nothing changed
    assert await _kept_records(heart) == 0
    assert [m for m in caplog.messages if "path=keyed_sweep" in m and "action=malformed" in m]
    cls.side_effect = lambda c1, c2: CORRECTED_20 if QUITO in (c1, c2) else UNRELATED
    assert await _paged_sweep(heart) == [False, True]  # retried next sleep, and a valid reply now acts


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize("conf", ["bad", float("nan"), 1.5], ids=["bad", "nan", "over_one"])
@pytest.mark.usefixtures("own_agent")
async def test_a_malformed_correction_on_write_flags_and_penalises_nothing(heart, monkeypatch, caplog, conf, keys):
    """Was flagged (and the old row's confidence lowered) as a refused correction; now a missing reply."""
    caplog.set_level("INFO", logger="nous.heart.facts")
    _setup(heart, monkeypatch, s=True, keys=keys, verdict={**CORRECTED, "confidence": conf})
    old, new = await _pair(heart, (JUNE_9, "2026-06-09"), (JUNE_2, "2026-06-02"), keys)
    assert old.active and old.superseded_by is None and old.confidence == 1.0
    assert new.active and new.contradiction_of is None
    assert [m for m in caplog.messages if "action=malformed" in m]


@pytest.mark.parametrize("switch", [False, True], ids=["switch_off", "switch_on"])
def test_judged_drops_a_malformed_reply_only_with_the_switch_on(switch):
    fm = FactManager.__new__(FactManager)
    fm._settings = SimpleNamespace(**(EXACT if switch else MAIN))
    for verdict in MALFORMED:
        assert (fm._judged("t", verdict) is None) is switch
    for verdict in (CORRECTED, UPDATE_NEW, {**UPDATE_NEW, "confidence": 0}, {**UPDATE_NEW, "confidence": 0.3}):
        assert fm._judged("t", verdict) is verdict  # a valid low confidence is a judgment, recorded by the caller
    assert fm._judged("t", None) is None


# Activation gates, round 2 (Codex, 2026-12-14): a failed band judgment keeps a distinct claim, a correction
# ingested before its claim is judged in statement order, and a correction the budget deferred is judged later.

OPENED_QUITO = "The head office first opened in the city of Quito."
OPENED_LIMA = "The head office first opened in the city of Lima, not Quito."
LIMA_CORRECTED = {**CORRECTED, "corrected_claim": "Quito", "corrected_to": "Lima"}


def _keep_both_lines(caplog) -> list[str]:
    """The deferred keep-both log lines, from ``reason=`` on."""
    lines = [r.getMessage() for r in caplog.records if r.name == "nous.heart.facts"]
    return [m.split("action=deferred_keep_both ")[1] for m in lines if "action=deferred_keep_both" in m]


async def _graph_edges(heart) -> int:
    from sqlalchemy import text

    async with heart.db.session() as s:
        q = "SELECT count(*) FROM brain.graph_edges WHERE agent_id = :a"
        return (await s.execute(text(q), {"a": heart.facts.agent_id})).scalar_one()


@pytest.mark.postgres_only
@pytest.mark.parametrize("second_dated", [True, False], ids=["equal_start", "undated_second"])
@pytest.mark.parametrize(
    ("reply", "sim"),
    [
        ({**UPDATE_NEW, "confidence": "bad"}, 0.9),
        ({**UPDATE_NEW, "confidence": 1.5}, 0.9),
        (None, 0.9),  # the classifier call failed
        ("budget", 0.9),  # the hourly band budget is spent
        ({**UPDATE_NEW, "relation": "REFINEMENT"}, 0.82),  # below 0.85, and the dedup tiebreaker failed
    ],
    ids=["malformed_conf", "over_one", "no_reply", "budget_spent", "tiebreaker_failed"],
)
@pytest.mark.usefixtures("own_agent")
async def test_a_failed_band_judgment_keeps_a_distinct_claim_as_its_own_row(
    heart, monkeypatch, caplog, reply, sim, second_dated
):
    """Codex round 2, item 2: dedup at 0.80, no keys. Quito then "Lima, not Quito" with no usable verdict returned
    the old id, left one row and raised its confirmation count. Now the second claim is its own row: nothing
    confirmed, no edge, no penalty, judged later, and one keep-both line counts it."""
    caplog.set_level("INFO", logger="nous.heart.facts")
    cls = _setup(heart, monkeypatch, s=True, verdict=None if reply == "budget" else reply)
    _flags(heart, s=True, r2=False, fact_native_cosine_threshold=0.80, **EXACT)
    monkeypatch.setattr(heart.facts, "_band_budget_ok", lambda: reply != "budget")
    monkeypatch.setattr(heart.facts, "is_distinct_fact", AsyncMock(return_value=None))
    a = await _learn(heart, None, OPENED_QUITO, 1.0, valid_from="2026-01-15")
    async with heart.db.session() as session:
        count = (await _row(session, a)).confirmation_count
    b = await _learn(heart, None, OPENED_LIMA, sim, **({"valid_from": "2026-01-15"} if second_dated else {}))
    assert b != a
    async with heart.db.session() as session:
        old, new = await _row(session, a), await _row(session, b)
    assert old.active and old.confirmation_count == count and old.confidence == 1.0
    assert new.active and new.contradiction_of is None and new.content == OPENED_LIMA
    assert await _graph_edges(heart) == 0
    assert cls.await_count == (reply != "budget")  # the band only: the dupe is left out of this write's resolvers
    if reply == "budget":
        reason = "band_budget_spent"
    elif reply is None:
        reason = "band_missing"
    else:
        reason = "band_tiebreaker_no_verdict" if reply["relation"] == "REFINEMENT" else "band_malformed"
    assert _keep_both_lines(caplog) == [f"reason={reason} same_subject=True"]


@pytest.mark.postgres_only
@pytest.mark.parametrize("reply", [{**UPDATE_NEW, "confidence": "bad"}, None], ids=["malformed_conf", "no_reply"])
@pytest.mark.usefixtures("own_agent")
async def test_a_failed_band_judgment_still_confirms_the_same_claim(heart, monkeypatch, reply):
    """True duplicates keep the existing path: the same words (case and punctuation aside) are confirmed."""
    _setup(heart, monkeypatch, s=True, verdict=reply)
    _flags(heart, s=True, r2=False, fact_native_cosine_threshold=0.80, **EXACT)
    monkeypatch.setattr(heart.facts, "_band_budget_ok", lambda: True)
    a = await _learn(heart, None, OPENED_QUITO, 1.0)
    b = await _learn(heart, None, "the head office first opened in the city of Quito", 0.9)
    assert b == a


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_deferred_band_correction_is_judged_by_the_next_sleep(heart, monkeypatch):
    """The Codex repro's second claim retracts the first: kept as its own row on a malformed reply, then judged by
    the deferred-correction pass and replaced once a valid verdict comes."""
    cls = _setup(heart, monkeypatch, s=True, verdict={**UPDATE_NEW, "confidence": "bad"})
    _flags(heart, s=True, r2=False, fact_native_cosine_threshold=0.80, **EXACT)
    monkeypatch.setattr(heart.facts, "_band_budget_ok", lambda: True)
    a = await _learn(heart, None, OPENED_QUITO, 1.0)
    b = await _learn(heart, None, OPENED_LIMA, 0.9)
    cls.return_value = LIMA_CORRECTED
    assert await heart.facts.retry_deferred_corrections() == 1
    assert await heart.facts.retry_deferred_corrections() == 0
    async with heart.db.session() as session:
        old, new = await _row(session, a), await _row(session, b)
    assert old.active is False and old.superseded_by == b and new.active
    assert [c.args for c in cls.await_args_list[1:]] == [(OPENED_QUITO, OPENED_LIMA)]


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_ingested_before_its_claim_is_judged_in_statement_order(heart, monkeypatch, s, keys):
    """Codex round 2, item 3: June 2's correction is stored first, said five days after June 9. Under S statement
    time orders them, the correction is judged as NEW and June 9 is replaced. With S off only learned_at orders
    them, which puts June 9 last: no correction of it, both stay, flagged."""
    from datetime import timedelta

    cls = _setup(heart, monkeypatch, s=s, keys=keys)
    cls.side_effect = lambda old, new: CORRECTED if (old, new) == (JUNE_9, JUNE_2) else CONTRADICTION
    said = datetime(2026, 6, 20, tzinfo=UTC)
    corr = await _learn(heart, None, JUNE_2, 1.0, keys=keys, valid_from="2026-06-02", mentioned_at=said)
    orig = await _learn(
        heart, None, JUNE_9, 0.97, keys=keys, valid_from="2026-06-09", mentioned_at=said - timedelta(days=5)
    )
    async with heart.db.session() as session:
        c, o = await _row(session, corr), await _row(session, orig)
    assert c.active and (c.valid_from, c.valid_to) == (D(2026, 6, 2), None)
    if s:
        assert o.active is False and o.superseded_by == corr and c.contradiction_of is None
        assert [x.args for x in cls.await_args_list] == [(JUNE_9, JUNE_2)]
    else:
        assert o.active and (o.contradiction_of == corr or c.contradiction_of == orig)
        assert [x.args for x in cls.await_args_list] == [(JUNE_2, JUNE_9)]


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", [None, "text", "inactive"])
@pytest.mark.usefixtures("own_agent")
async def test_a_deferred_subject_correction_is_retried_once_while_its_rows_hold(heart, monkeypatch, change):
    """Codex round 2, item 3: the summary route (no keys), a point correction the key budget deferred. The sleep
    pass judges it once the budget is back, and only while both rows are live and unchanged."""
    verdict = {**CORRECTED, "corrected_claim": "2026-01-15", "corrected_to": "2026-01-10"}
    cls = _setup(heart, monkeypatch, s=True, verdict=verdict)
    first = await _learn(heart, None, QUITO, 1.0, event_date="2026-01-15")
    monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: False)
    second = await _learn(heart, None, POINT_CORRECTION, 0.97, valid_from="2026-01-10")
    assert cls.await_count == 0
    assert await heart.facts.retry_deferred_corrections() == 0  # budget still spent: the record stays
    monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: True)
    if change == "text":
        await _edit(heart, first, content=QUITO.replace("moved", "relocated"))
    elif change == "inactive":
        await _edit(heart, first, active=False)
    assert await heart.facts.retry_deferred_corrections() == (change is None)
    assert cls.await_count == (change is None)
    assert await heart.facts.retry_deferred_corrections() == 0 and cls.await_count == (change is None)
    async with heart.db.session() as session:
        old = await _row(session, first)
    assert (old.superseded_by == second) is (change is None)


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.usefixtures("own_agent")
async def test_the_scan_judges_a_correction_ingested_first_in_statement_order(heart, monkeypatch, s):
    """The contradiction scan at cosine 0.90, the subject path's budget spent (the summary route's deferral): as the
    subject and keyed paths, under S the stored correction is judged as NEW and replaces."""
    from datetime import timedelta

    cls = _setup(heart, monkeypatch, s=s)
    cls.side_effect = lambda old, new: CORRECTED if (old, new) == (JUNE_9, JUNE_2) else CONTRADICTION
    monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: False)  # only the scan, which no budget gates
    said = datetime(2026, 6, 20, tzinfo=UTC)
    corr = await _learn(heart, None, JUNE_2, 1.0, valid_from="2026-06-02", mentioned_at=said)
    orig = await _learn(heart, None, JUNE_9, 0.9, valid_from="2026-06-09", mentioned_at=said - timedelta(days=5))
    async with heart.db.session() as session:
        c, o = await _row(session, corr), await _row(session, orig)
    assert c.active
    assert (o.active is False and o.superseded_by == corr) is s
    assert [x.args for x in cls.await_args_list] == [(JUNE_9, JUNE_2) if s else (JUNE_2, JUNE_9)]


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
async def test_a_statement_order_tie_keeps_ingestion_order_and_replaces_nothing(heart, session, monkeypatch, keys):
    """One transaction, no statement times: no reliable order, so the pair is judged as ingested and the correction
    (judged as OLD) replaces nothing; both stay, flagged."""
    cls = _setup(heart, monkeypatch, s=True, keys=keys)
    cls.side_effect = lambda old, new: CORRECTED if (old, new) == (JUNE_9, JUNE_2) else CONTRADICTION
    corr = await _learn(heart, session, JUNE_2, 1.0, keys=keys, valid_from="2026-06-02")
    orig = await _learn(heart, session, JUNE_9, 0.97, keys=keys, valid_from="2026-06-09")
    c, o = await _row(session, corr), await _row(session, orig)
    assert c.active and o.active
    assert [x.args for x in cls.await_args_list] == [(JUNE_2, JUNE_9)]


# Round 3a (Codex round-2 answers, section 3 and section 2's last sentences): the deferred-correction retry acts
# only on rows unchanged since its judgment, keeps a stable fingerprint, is recorded on every unjudged reply and
# cannot starve records behind ones whose replies keep failing.

POINT_VERDICT = {**CORRECTED, "corrected_claim": "2026-01-15", "corrected_to": "2026-01-10"}


async def _spent_budget_point(heart, monkeypatch, **dates):
    """QUITO on 2026-01-15, then POINT_CORRECTION with the key budget spent: one deferred record."""
    cls = _setup(heart, monkeypatch, s=True, verdict=POINT_VERDICT)
    first = await _learn(heart, None, QUITO, 1.0, event_date="2026-01-15", **dates.get("first", {}))
    monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: False)
    second = await _learn(heart, None, POINT_CORRECTION, 0.97, valid_from="2026-01-10", **dates.get("second", {}))
    monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: True)
    return cls, first, second


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_deferred_retry_never_applies_a_judgment_to_a_row_changed_meanwhile(heart, monkeypatch):
    """Codex: the old text was changed to an unrelated claim from a second connection while the model judged the
    pair, and the retry still retired it. The rows are now locked and read fresh after the judgment."""
    cls, first, second = await _spent_budget_point(heart, monkeypatch)

    async def judge(old_text, new_text):
        await _edit(heart, first, content="The office has a new coffee machine.")
        return POINT_VERDICT

    cls.side_effect = judge
    assert await heart.facts.retry_deferred_corrections() == 0
    assert cls.await_count == 1
    assert await heart.facts.retry_deferred_corrections() == 0 and cls.await_count == 1  # voided: done
    async with heart.db.session() as session:
        old, new = await _row(session, first), await _row(session, second)
    assert old.active and old.superseded_by is None and new.active


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_deferred_record_survives_a_statement_time_stored_at_another_offset(heart, monkeypatch):
    """Codex: a mentioned_at at -05:00 came back from PostgreSQL in UTC, the fingerprint changed and the record was
    voided unjudged. Timestamps are hashed in UTC."""
    from datetime import timedelta, timezone

    said = datetime(2026, 6, 20, 9, tzinfo=timezone(timedelta(hours=-5)))
    cls, first, second = await _spent_budget_point(
        heart,
        monkeypatch,
        first={"mentioned_at": datetime(2026, 6, 1, tzinfo=UTC)},
        second={"mentioned_at": said},
    )
    assert await heart.facts.retry_deferred_corrections() == 1
    assert cls.await_count == 1
    async with heart.db.session() as session:
        assert (await _row(session, first)).superseded_by == second


@pytest.mark.postgres_only
@pytest.mark.parametrize("miss", ["no_reply", "malformed", "candidate_cap"])
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_no_judge_ruled_on_at_write_is_retried(heart, monkeypatch, miss):
    """Codex: with budget left but no subject verdict on the summary point-to-state pair, two retries returned 0
    and 0: only a spent budget recorded the pair. A missing or malformed reply and a candidate-cap skip do too."""
    from nous.heart import facts as F

    cls = _setup(heart, monkeypatch, s=True, verdict={**POINT_VERDICT, "confidence": "bad"})
    if miss != "malformed":
        cls.return_value = None
    if miss == "candidate_cap":
        monkeypatch.setattr(F, "_SUBJECT_SUPERSESSION_CANDIDATES", 0)
    first = await _learn(heart, None, QUITO, 1.0, event_date="2026-01-15")
    second = await _learn(heart, None, POINT_CORRECTION, 0.97, valid_from="2026-01-10")
    cls.return_value = POINT_VERDICT
    assert await heart.facts.retry_deferred_corrections() == 1
    assert await heart.facts.retry_deferred_corrections() == 0
    async with heart.db.session() as session:
        assert (await _row(session, first)).superseded_by == second


async def _recorded(heart, place: str, times: int = 1, **cols) -> tuple:
    """QUITO and POINT_CORRECTION about ``place`` stored directly, and their deferred record written ``times``."""
    async with heart.db.session() as s:
        rows = [
            Fact(
                agent_id=heart.facts.agent_id,
                content=text.replace("office", place),
                subject=f"{place} location",
                learned_at=datetime(2026, 11, day, tzinfo=UTC),
                **{"active": True, **cols},
            )
            for text, day in ((QUITO, 1), (POINT_CORRECTION, 2))
        ]
        s.add_all(rows)
        await s.flush()
        for _ in range(times):
            await heart.facts._defer_correction(*rows, s)
            await s.commit()
        return rows[0].id, rows[1].id


async def _judged_places(heart, cls, **kw) -> list[str]:
    """One retry pass: the place of every pair the classifier was asked about, in order."""
    before = cls.await_count
    await heart.facts.retry_deferred_corrections(**kw)
    return [c.args[0].split()[1] for c in cls.await_args_list[before:]]


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_failing_deferred_records_never_starve_the_rest(heart, monkeypatch):
    """Codex: ten oldest records whose replies keep failing starved the rest for 30 days. Keys are distinct before
    the limit, and a failed attempt goes to the back."""
    cls = _setup(heart, monkeypatch, s=True, verdict=None)  # every reply missing
    await _recorded(heart, "office", times=2)  # recorded first, and twice
    await _recorded(heart, "branch")

    async def judged(limit: int) -> list[str]:
        return await _judged_places(heart, cls, limit=limit)

    assert await judged(2) == ["office", "branch"]  # both keys, not the office's twice
    assert await judged(1) == ["office"]
    assert await judged(1) == ["branch"]  # the office's failed last: the branch's turn
    assert await judged(1) == ["office"]


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_competing_deferred_retries_apply_a_record_once(heart, monkeypatch):
    """Two sleeps judge one record at once: the second to lock the rows finds it done and applies nothing."""
    import asyncio

    cls, first, second = await _spent_budget_point(heart, monkeypatch)
    both_judging = asyncio.Event()

    async def judge(old_text, new_text):
        if cls.await_count == 2:
            both_judging.set()
        await both_judging.wait()
        return POINT_VERDICT

    cls.side_effect = judge
    retry = heart.facts.retry_deferred_corrections
    assert sorted(await asyncio.wait_for(asyncio.gather(retry(), retry()), 30)) == [0, 1]
    async with heart.db.session() as session:
        assert (await _row(session, first)).superseded_by == second


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_only_the_scan_saw_unjudged_is_retried(heart, monkeypatch):
    """Cosine 0.90 under a 0.95 supersession threshold: only the contradiction scan meets the pair, and its reply
    is missing. Recorded there too."""
    cls = _setup(heart, monkeypatch, s=True, verdict=None)
    _flags(heart, s=True, r2=False, fact_supersession_threshold=0.95, **EXACT)
    ids = [
        await _learn(heart, None, JUNE_9, 1.0, valid_from="2026-06-09"),
        await _learn(heart, None, JUNE_2, 0.9, valid_from="2026-06-02"),
    ]
    assert cls.await_count == 1
    cls.return_value = CORRECTED
    assert await heart.facts.retry_deferred_corrections() == 1
    async with heart.db.session() as session:
        assert (await _row(session, ids[0])).superseded_by == ids[1]


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_deferred_record_whose_apply_raises_stops_neither_the_pass_nor_later_sleeps(heart, monkeypatch):
    """Review of round 2: an error on one record aborted the pass (the sleep swallows it), and with nothing marked
    that record led and aborted every later sleep. It is now marked tried, the pass goes on, and it goes last."""
    cls = _setup(heart, monkeypatch, s=True)
    unrelated = {**UPDATE_NEW, "relation": "UNRELATED"}
    cls.side_effect = lambda old, new: POINT_VERDICT if "office" in old else unrelated
    monkeypatch.setattr(heart.facts, "_apply_correction", AsyncMock(side_effect=RuntimeError("boom")))
    for place in ("office", "branch", "depot"):
        await _recorded(heart, place)
    assert await _judged_places(heart, cls, limit=2) == ["office", "branch"]  # the branch's judged after the error
    assert await _judged_places(heart, cls, limit=1) == ["depot"]  # never tried: ahead of the failed office
    assert await _judged_places(heart, cls, limit=1) == ["office"]
    assert await _judged_places(heart, cls) == ["office"]  # the branch and the depot are done


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_retry_pass_judges_at_most_ten_and_reads_past_voided_records(heart, monkeypatch):
    """Ten judgments a pass by default. A record voided unjudged (a row gone inactive) spends none of the limit."""
    cls = _setup(heart, monkeypatch, s=True, verdict=None)
    for n in range(2):  # the oldest records, voided
        await _recorded(heart, f"void{n}", active=False)
    for n in range(11):
        await _recorded(heart, f"site{n}")
    assert await _judged_places(heart, cls) == [f"site{n}" for n in range(10)]
    assert await _judged_places(heart, cls, limit=1) == ["site10"]


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_retry_ignores_records_older_than_thirty_days_and_other_agents(heart, monkeypatch):
    from sqlalchemy import text as sql

    cls = _setup(heart, monkeypatch, s=True, verdict=None)
    for place in ("old", "foreign", "fresh"):
        await _recorded(heart, place)
    agent, other = heart.facts.agent_id, f"{heart.facts.agent_id}-other"
    q = (
        "UPDATE nous_system.events SET created_at = now() - interval '31 days' WHERE agent_id = :a AND data->>'key' = "
        "(SELECT data->>'key' FROM nous_system.events WHERE agent_id = :a ORDER BY created_at LIMIT 1)"
    )
    move = (
        "UPDATE nous_system.events SET agent_id = :o WHERE agent_id = :a AND data->>'key' = "
        "(SELECT data->>'key' FROM nous_system.events WHERE agent_id = :a AND created_at > now() - interval '1 day' "
        "ORDER BY created_at LIMIT 1)"
    )
    try:
        async with heart.db.session() as s:
            await s.execute(sql(q), {"a": agent})  # the "old" pair's record
            await s.execute(sql(move), {"a": agent, "o": other})  # the "foreign" pair's record
            await s.commit()
        assert await _judged_places(heart, cls) == ["fresh"]
    finally:
        async with heart.db.session() as s:
            await s.execute(sql("DELETE FROM nous_system.events WHERE agent_id = :o"), {"o": other})
            await s.commit()


def test_the_deferred_fingerprint_reads_every_timestamp_in_utc():
    """As the database stores them: a naive statement time is UTC, an offset is converted."""
    from datetime import timedelta, timezone
    from uuid import UUID

    def key(said: datetime) -> str:
        old = Fact(id=UUID(int=1), content=QUITO, subject="s", learned_at=datetime(2026, 11, 1, tzinfo=UTC))
        new = Fact(id=UUID(int=2), content=POINT_CORRECTION, subject="s", learned_at=datetime(2026, 11, 2))
        new.mentioned_at = said
        return FactManager._deferred_key(old, new)

    utc = key(datetime(2026, 6, 20, 14, tzinfo=UTC))
    assert key(datetime(2026, 6, 20, 14)) == utc
    assert key(datetime(2026, 6, 20, 9, tzinfo=timezone(timedelta(hours=-5)))) == utc
    assert key(datetime(2026, 6, 20, 15, tzinfo=UTC)) != utc


# Round 3 (Codex round 2 answers, item 4): FactExtractor's Leg 1 dedup with the F377 tiebreaker on and no verdict.

OFFICE_QUITO = "The office moved to Quito on 2026-01-15."
OFFICE_LIMA = "The office moved to Lima on 2026-01-15."
OFFICE_QUITO_AGAIN = "the office moved to Quito on 2026-01-15"  # the same words


class _TextVectors:
    """The embedder: each text at its own cosine to the first one."""

    def __init__(self, sims: dict[str, float]) -> None:
        self._sims = sims

    async def embed(self, text: str, fail_fast: bool = False) -> list[float]:
        return _vec(self._sims[text])


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["exact", "main"])
@pytest.mark.parametrize("second_dated", [True, False], ids=["equal_start", "undated_second"])
@pytest.mark.parametrize("sim", [0.93, 0.96])
@pytest.mark.parametrize(("second", "folds"), [(OFFICE_LIMA, False), (OFFICE_QUITO_AGAIN, True)], ids=["lima", "same"])
@pytest.mark.parametrize("reply", [None, {"verdict": "SAME"}, {"verdict": None}], ids=["no_reply", "label", "null"])
@pytest.mark.parametrize("producer", ["candidates", "extracted"])
@pytest.mark.usefixtures("own_agent")
async def test_leg1_keeps_another_claim_when_the_tiebreaker_gives_no_verdict(
    heart, monkeypatch, caplog, producer, reply, sim, second_dated, second, folds, switch
):
    """Codex: tiebreaker on, threshold 0.92, no verdict: Leg 1 returned Quito's id for "moved to Lima" at 0.93 and
    0.96 (equal starts, or an undated second claim) and the producer skipped the write. Now another claim is its
    own row, a malformed verdict too, and at 0.96 Leg 2 does not confirm it either; the same words still fold.
    Admission (heuristic, live) keeps it as well. Off, main's fold."""
    from nous import handlers as handlers_module
    from nous.handlers.fact_extractor import FactExtractor
    from nous.heart.admission import AdmissionConfig, AdmissionController

    caplog.set_level("INFO", logger="nous.heart.facts")
    _setup(heart, monkeypatch, s=True, switch=switch, verdict=None)
    tiebreaker = AsyncMock(return_value=reply)  # the model call behind is_distinct_fact
    monkeypatch.setattr(handlers_module, "call_background_llm_structured", tiebreaker)
    monkeypatch.setattr(heart.facts, "embeddings", _TextVectors({OFFICE_QUITO: 1.0, second: sim}))
    config = AdmissionConfig(shadow_mode=False, utility_llm_enabled=False)
    monkeypatch.setattr(heart.facts, "_admission_controller", AdmissionController(config=config))
    settings = heart.facts._settings.model_copy(update={"fact_dedup_tiebreaker_enabled": True})
    assert settings.fact_dedup_threshold == 0.92 and settings.fact_native_cosine_threshold == 0.95
    ext = FactExtractor(heart, settings, None, dedup_via_search=True)

    async def store(content: str, dated: bool) -> list:
        fact = {"content": content, "subject": "office location", **({"valid_from": "2026-01-15"} if dated else {})}
        if producer == "candidates":
            return await ext._store_candidate_facts([fact], "?")
        return await ext._store_extracted_facts([{**fact, "confidence": 0.9}], "?", None)

    (a,) = await store(OFFICE_QUITO, True)
    (b,) = await store(second, second_dated)
    assert tiebreaker.await_count == 1  # Leg 1 asked
    assert (b == a) is (folds or not switch)
    async with heart.db.session() as session:
        rows = (await session.execute(select(Fact).where(Fact.agent_id == heart.facts.agent_id))).scalars().all()
    assert all(r.active for r in rows)
    assert sorted(r.content for r in rows) == ([OFFICE_QUITO] if b == a else sorted([OFFICE_QUITO, second]))
    # One line per kept claim, from Leg 1 whether or not Leg 2 found the pair again; none for a fold.
    assert _keep_both_lines(caplog) == ([] if b == a else ["reason=leg1_tiebreaker_no_verdict same_subject=True"])


@pytest.mark.parametrize(
    ("old", "new", "same"),
    [("Office location", "office location", True), ("office", "head office", False), (None, None, False)],
)
def test_a_keep_both_line_says_whether_the_sleep_query_judges_the_pair_again(caplog, old, new, same):
    """F031's sleep query pairs only equal non-null subjects (LOWER on both sides)."""
    caplog.set_level("INFO", logger="nous.heart.facts")
    FactManager._log_keep_both("band_missing", old, new)
    assert _keep_both_lines(caplog) == [f"reason=band_missing same_subject={same}"]


# Round 4 (Codex round 3 answers, item 1, B): after Leg 1 gave no verdict, a weak band verdict folded the claim.

WEAK_BAND = {
    "weak_update": {"relation": "UPDATE", "current_fact": "new", "confidence": 0.3},
    "weak_refinement": {"relation": "REFINEMENT", "current_fact": "new", "confidence": 0.3},  # the nearest to DUPLICATE
    "directionless": {"relation": "UPDATE", "current_fact": "", "confidence": 0.9},
}


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["exact", "main"])
@pytest.mark.parametrize("second_dated", [True, False], ids=["equal_start", "undated_second"])
@pytest.mark.parametrize("sim", [0.93, 0.96])
@pytest.mark.parametrize("native", [0.80, 0.95])
@pytest.mark.parametrize(("second", "folds"), [(OFFICE_LIMA, False), (OFFICE_QUITO_AGAIN, True)], ids=["lima", "same"])
@pytest.mark.parametrize("band", list(WEAK_BAND))
@pytest.mark.parametrize("producer", ["candidates", "extracted"])
@pytest.mark.usefixtures("own_agent")
async def test_a_weak_band_verdict_never_folds_a_claim_leg1_left_unjudged(
    heart, monkeypatch, caplog, producer, band, native, sim, second_dated, second, folds, switch
):
    """Codex round 3: native dedup at 0.80, Leg 1's tiebreaker silent, then a band UPDATE at confidence 0.30 at
    cosine 0.93 folded Lima into Quito (4/4). Only positive duplicate evidence folds such a claim now: a weak or a
    directionless band verdict keeps both, with one keep-both line. Same words fold; off, main's."""
    from nous import handlers as handlers_module
    from nous.handlers.fact_extractor import FactExtractor

    caplog.set_level("INFO", logger="nous.heart.facts")
    _setup(heart, monkeypatch, s=True, switch=switch, verdict=WEAK_BAND[band])
    _flags(heart, s=True, r2=False, fact_native_cosine_threshold=native, **(EXACT if switch else MAIN))
    monkeypatch.setattr(heart.facts, "_band_budget_ok", lambda: True)
    monkeypatch.setattr(handlers_module, "call_background_llm_structured", AsyncMock(return_value=None))
    monkeypatch.setattr(heart.facts, "embeddings", _TextVectors({OFFICE_QUITO: 1.0, second: sim}))
    settings = heart.facts._settings.model_copy(update={"fact_dedup_tiebreaker_enabled": True})
    ext = FactExtractor(heart, settings, None, dedup_via_search=True)

    async def store(content: str, dated: bool) -> list:
        fact = {"content": content, "subject": "office location", **({"valid_from": "2026-01-15"} if dated else {})}
        if producer == "candidates":
            return await ext._store_candidate_facts([fact], "?")
        return await ext._store_extracted_facts([{**fact, "confidence": 0.9}], "?", None)

    (a,) = await store(OFFICE_QUITO, True)
    (b,) = await store(second, second_dated)
    assert (b == a) is (folds or not switch)
    async with heart.db.session() as session:
        rows = (await session.execute(select(Fact).where(Fact.agent_id == heart.facts.agent_id))).scalars().all()
    assert all(r.active for r in rows)
    assert sorted(r.content for r in rows) == ([OFFICE_QUITO] if b == a else sorted([OFFICE_QUITO, second]))
    reason = "band_weak_verdict" if native <= sim < 0.95 else "leg1_tiebreaker_no_verdict"  # the band ran
    assert _keep_both_lines(caplog) == ([] if b == a else [f"reason={reason} same_subject=True"])


# Codex round-5 answers, item 2: a row edited while the judge ran is never retired on the verdict about its old text.
JUNE_9_QUITO = JUNE_9.replace("Lima", "Quito")


def _editing_judge(heart, fact_id, change: str, verdict: dict = CORRECTED, said: str = "Lima", to: str = JUNE_9_QUITO):
    """A judge that, on its first call, commits an edit of ``fact_id`` to ``to`` from a second connection (or, for
    the control, only opens one), then rules ``verdict`` on an old text naming ``said`` and UNRELATED on any other."""
    edited = []

    async def judge(old: str, new: str) -> dict:
        if not edited:
            edited.append(True)
            if change == "edited":
                await _edit(heart, fact_id, content=to)
            else:
                async with heart.db.session() as s:
                    await s.get(Fact, fact_id)
        return dict(verdict) if said in old else dict(UNRELATED)

    return judge


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["edited", "none"])
@pytest.mark.parametrize("path", ["subject", "keyed", "scan"])
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_rechecks_its_rows_after_the_judgment(heart, monkeypatch, path, change):
    """S off: Lima from June 9, then the June 2 correction at cosine 0.97. While the judge runs a second connection
    edits the original to Quito: the verdict on the Lima text retires nothing. Unchanged, it still replaces."""
    cls = _setup(heart, monkeypatch, s=False, keys=path == "keyed", verdict=CORRECTED)
    subject = "unknown" if path == "scan" else "office location"
    slot = ("user", "residence") if path == "keyed" else None
    first = await _learn_as(heart, JUNE_9, "2026-06-09", 1.0, slot, subject)
    cls.side_effect = _editing_judge(heart, first, change)
    second = await _learn_as(heart, JUNE_2, "2026-06-02", 0.97, slot, subject)
    async with heart.db.session() as session:
        old, new = await _row(session, first), await _row(session, second)
    assert cls.await_count >= 1 and new.active and new.superseded_by is None
    if change == "edited":
        assert old.active and old.superseded_by is None and old.content == JUNE_9_QUITO
        assert new.contradiction_of is None  # abstained: a verdict on another text flags nothing
    else:
        assert old.active is False and old.superseded_by == second


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["edited", "none"])
@pytest.mark.usefixtures("own_agent")
async def test_a_swept_correction_rechecks_its_rows_after_the_judgment(heart, monkeypatch, change):
    """The keyed sweep, S off: the same edit during the judgment leaves the original and records no keep-both."""
    cls, _budget, old, new = await _kept_pair(heart, monkeypatch, verdict=CORRECTED)
    await _edit(heart, old.id, content=JUNE_9, valid_from=D(2026, 6, 9))
    await _edit(heart, new.id, content=JUNE_2, valid_from=D(2026, 6, 2))
    cls.side_effect = _editing_judge(heart, old.id, change)
    assert await _sweep(heart) == [change == "none"]
    async with heart.db.session() as session:
        o = await _row(session, old.id)
    assert cls.await_count == 1
    if change == "edited":
        assert o.active and o.superseded_by is None and o.content == JUNE_9_QUITO
        assert await _kept_records(heart) == 0  # abstained, so judged again on its new text
    else:
        assert o.active is False and o.superseded_by == new.id


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.usefixtures("own_agent")
async def test_a_correction_whose_day_is_held_is_deferred_to_the_retry(heart, monkeypatch, keys):
    """Another transaction holds June 9: the write never waits for it (it holds its own day, out of order), retires
    nothing and records the pair; the retry, once the day is free, replaces the original."""
    from sqlalchemy import text

    cls = _setup(heart, monkeypatch, s=False, keys=keys, verdict=CORRECTED)
    first = await _learn(heart, None, JUNE_9, 1.0, keys=keys, valid_from="2026-06-09")
    async with heart.db.session() as holder:
        key = f"fact-day:{heart.facts.agent_id}:2026-06-09"
        await holder.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": key})
        second = await _learn(heart, None, JUNE_2, 0.97, keys=keys, valid_from="2026-06-02")
        async with heart.db.session() as session:
            assert (await _row(session, first)).active
        await holder.rollback()
    assert await heart.facts.retry_deferred_corrections() == 1
    async with heart.db.session() as session:
        assert (await _row(session, first)).superseded_by == second
    assert cls.await_count >= 2


# The same race for the other writes a judgment makes: the shared UPDATE supersede (one start, or none), the
# adjudicated UPDATE that closes the earlier start under S, and the adjudicated CONTRADICTION that flags both.
HEAD_QUITO = "The head office is located in the city of Quito."
HEAD_BOGOTA = "The head office is located in the city of Bogota."
WRITES = {
    "update": (False, UPDATE_NEW, (HEAD_QUITO, None), (HEAD_BOGOTA, None), 0.9),
    "adjudicated_update": (True, UPDATE_NEW, (QUITO, "2026-01-15"), (BOGOTA, "2026-07-01"), 0.97),
    "adjudicated_contradiction": (
        False,
        {**CONTRADICTION, "confidence": 0.99},
        (QUITO, "2026-01-15"),
        (BOGOTA, "2026-07-01"),
        0.97,
    ),
}


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["edited", "none"])
@pytest.mark.parametrize("path", ["subject", "keyed", "scan"])
@pytest.mark.parametrize("write", list(WRITES))
@pytest.mark.usefixtures("own_agent")
async def test_a_judged_write_rechecks_its_rows_after_the_judgment(heart, monkeypatch, write, path, change):
    """While the judge runs a second connection edits the first row to Lima: the verdict on the Quito text neither
    retires, closes nor flags it. Unchanged, each write still happens."""
    s, verdict, first, second, sim = WRITES[write]
    cls = _setup(heart, monkeypatch, s=s, keys=path == "keyed", verdict=verdict)
    subject = "unknown" if path == "scan" else "office location"
    slot = ("office", "location") if path == "keyed" else None
    a = await _learn_as(heart, first[0], first[1], 1.0, slot, subject)
    cls.side_effect = _editing_judge(heart, a, change, verdict, "Quito", first[0].replace("Quito", "Lima"))
    b = await _learn_as(heart, second[0], second[1], sim, slot, subject)
    async with heart.db.session() as session:
        old, new = await _row(session, a), await _row(session, b)
    assert cls.await_count >= 1 and new.active and new.superseded_by is None
    done = {
        "update": old.active is False and old.superseded_by == b,
        "adjudicated_update": old.active and old.valid_to == D(2026, 6, 30),
        "adjudicated_contradiction": old.active and new.contradiction_of == a,
    }[write]
    assert done is (change == "none")
    if change == "edited":
        assert old.active and old.valid_to is None and new.contradiction_of is None and "Lima" in old.content


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["edited", "none"])
@pytest.mark.usefixtures("own_agent")
async def test_a_swept_move_rechecks_its_rows_after_the_judgment(heart, monkeypatch, change):
    """The keyed sweep, S on: an UPDATE on the Quito text closes nothing once the row was edited meanwhile."""
    cls, _budget, old, _new = await _kept_pair(heart, monkeypatch, s=True)
    cls.side_effect = _editing_judge(heart, old.id, change, UPDATE_NEW, "Quito", QUITO.replace("Quito", "Lima"))
    await _sweep(heart)
    async with heart.db.session() as session:
        o = await _row(session, old.id)
    assert cls.await_count == 1 and o.active
    assert o.valid_to == (None if change == "edited" else D(2026, 6, 30))


UNDATED_QUITO = "The office is in Quito, in the old town near the main square."
BOGOTA_UPDATE = "The office is in Bogota now, in the old town near the main square."


async def _undated_quito(heart, monkeypatch):
    """Codex round-6 answers, item 2: dedup 0.80, S off, an undated Quito row stored and committed."""
    cls = _setup(heart, monkeypatch, s=False)
    _flags(heart, s=False, r2=False, fact_native_cosine_threshold=0.80, **EXACT)
    monkeypatch.setattr(heart.facts, "_band_budget_ok", lambda: True)
    return cls, await _learn(heart, None, UNDATED_QUITO, 1.0)


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["confirmed_and_dated", "none"])
@pytest.mark.usefixtures("own_agent")
async def test_a_band_verdict_on_a_dupe_dated_during_its_judgment_is_discarded(heart, monkeypatch, change):
    """While a 0.90 Bogota UPDATE was judged against undated Quito, a second learn confirmed Quito with June 9 and
    committed; the first writer then retired Quito and cut its confidence from the stale row. Now the dupe is
    locked and read fresh after the judgment: the verdict is discarded, Bogota still stored. The control applies."""
    cls, quito = await _undated_quito(heart, monkeypatch)

    async def judge(old: str, new: str) -> dict:
        if change != "none":  # a write outside the agent's lock (a learn now waits for it), committed meanwhile
            async with heart.db.session() as s:
                row = await s.get(Fact, quito)
                row.valid_from = row.valid_to = row.event_date = D(2026, 6, 9)
                await s.commit()
        return dict(UPDATE_NEW)

    cls.side_effect = judge
    bogota = await _learn(heart, None, BOGOTA_UPDATE, 0.9)
    async with heart.db.session() as session:
        q, b = await _row(session, quito), await _row(session, bogota)
    assert cls.await_count == 1 and b.active and bogota != quito
    if change == "none":
        assert q.active is False and q.superseded_by == bogota and q.confidence == pytest.approx(0.3)
    else:
        assert q.active and q.superseded_by is None and q.confidence == 1.0
        assert (q.valid_from, q.event_date) == (D(2026, 6, 9), D(2026, 6, 9))


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["retired", "dated", "none"])
@pytest.mark.usefixtures("own_agent")
async def test_a_date_copy_rechecks_the_dupe_under_its_row_lock(heart, monkeypatch, change):
    """A dated restatement confirms undated Quito and copies June 9 onto it. A second connection retiring Quito or
    dating it June 10 after the dedup read: no date is written onto a retired row or over another date, and since
    round 8 the restatement is kept as its own June 9 claim (the confirmation's recheck). The control copies June 9."""
    _cls, quito = await _undated_quito(heart, monkeypatch)
    band = heart.facts._classify_dupe_in_band

    async def racing_band(dupe, *args):
        async with heart.db.session() as s:
            row = await s.get(Fact, quito)
            if change == "retired":
                row.active = False
            elif change == "dated":
                row.valid_from = row.valid_to = row.event_date = D(2026, 6, 10)
            await s.commit()
        return await band(dupe, *args)

    monkeypatch.setattr(heart.facts, "_classify_dupe_in_band", racing_band)
    again = await _learn(heart, None, UNDATED_QUITO, 1.0, event_date=D(2026, 6, 9))
    async with heart.db.session() as session:
        q, a = await _row(session, quito), await _row(session, again)
    assert (again == quito) is (change == "none")
    expected = {"retired": None, "dated": D(2026, 6, 10), "none": D(2026, 6, 9)}[change]
    assert (q.valid_from, q.event_date) == (expected, expected)
    assert a.active and a.event_date == D(2026, 6, 9)


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_failed_band_recheck_keeps_the_new_fact(heart, monkeypatch):
    """The recheck's row lock fails (a lock timeout or deadlock, here a failing statement): its savepoint undoes
    only the check, the verdict is discarded and Bogota is still stored. Before, the whole learn failed."""
    cls, quito = await _undated_quito(heart, monkeypatch)
    cls.return_value = dict(UPDATE_NEW)

    async def failing_lock(session, *ids):
        await session.execute(sa.text("SELECT 1 / 0"))

    monkeypatch.setattr(heart.facts, "_lock_pair", failing_lock)
    bogota = await _learn(heart, None, BOGOTA_UPDATE, 0.9)
    async with heart.db.session() as session:
        q, b = await _row(session, quito), await _row(session, bogota)
    assert cls.await_count == 1 and b.active and q.active and q.superseded_by is None and q.confidence == 1.0


QUITO_AGAIN = "The office is in Quito, in the old town by the main square, as before."
QUITO_ONCE_MORE = "The office is in Quito, in the old town close to the main square."
REFINES = {"relation": "REFINEMENT", "current_fact": "", "confidence": 0.9}


async def _restating_quito(heart, monkeypatch, sim: float):
    """Codex round-7 answers, item 1: S off, dedup 0.80, undated Quito. At 0.82 the band's tiebreaker rules the
    restatement a duplicate (scripted); at 0.99 no classifier is asked."""
    cls, quito = await _undated_quito(heart, monkeypatch)
    if sim < 0.95:
        cls.return_value = dict(REFINES)
        monkeypatch.setattr(heart.facts, "is_distinct_fact", AsyncMock(return_value=False))
    else:
        monkeypatch.setattr(heart.facts, "_llm", None)
    return quito


async def _count(heart, fact_id) -> int:
    async with heart.db.session() as session:
        return (await _row(session, fact_id)).confirmation_count


@pytest.mark.postgres_only
@pytest.mark.parametrize("race", ["other_day", "retired", "same_day", "learned"])
@pytest.mark.parametrize("sim", [0.82, 0.99])
@pytest.mark.usefixtures("own_agent")
async def test_a_confirmation_rechecks_a_dupe_changed_after_its_duplicate_read(heart, monkeypatch, sim, race):
    """A June 10 restatement of undated Quito is paused after its duplicate read. Meanwhile a write outside the
    agent's lock dates Quito June 9, or retires it. Before, the first learn then confirmed that same row: June 10
    was lost, and the count rose on a June 9 or retired row. Now it keeps June 10 as its own claim. The same-day
    control, Quito dated June 10, still merges. A second learn of June 9 (Codex's repro) now waits for the first's
    commit (round 9, the agent's writers one at a time) and is stored beside it."""
    quito = await _restating_quito(heart, monkeypatch, sim)
    find, after = heart.facts._find_duplicate, {}

    async def race_now() -> None:
        if race == "learned":
            second = _learn(heart, None, QUITO_ONCE_MORE, sim, event_date=D(2026, 6, 9))
            after["second"] = asyncio.create_task(second)
            await asyncio.wait({after["second"]}, timeout=1)  # it waits for this writer's commit
        else:
            async with heart.db.session() as s:
                row = await s.get(Fact, quito)
                if race == "retired":
                    row.active = False
                else:
                    row.valid_from = row.valid_to = row.event_date = D(2026, 6, 9 if race == "other_day" else 10)
                await s.commit()
        after["count"] = await _count(heart, quito)

    async def paused(*args, **kwargs):
        found = await find(*args, **kwargs)
        if not after:  # the first learn only: the second's own read passes through
            after["race"] = True
            await asyncio.wait_for(race_now(), 30)
        return found

    monkeypatch.setattr(heart.facts, "_find_duplicate", paused)
    first = await asyncio.wait_for(_learn(heart, None, QUITO_AGAIN, sim, event_date=D(2026, 6, 10)), 60)
    second = await asyncio.wait_for(after["second"], 60) if race == "learned" else None
    async with heart.db.session() as session:
        q, a = await _row(session, quito), await _row(session, first)
        b = await _row(session, second) if second else None
    if race in ("same_day", "learned"):
        assert first == quito and q.confirmation_count == after["count"] + 1
        assert (q.valid_from, q.event_date) == (D(2026, 6, 10), D(2026, 6, 10))
        if b is not None:
            assert second != quito and b.active and b.event_date == D(2026, 6, 9)
        return
    assert first != quito and a.active and (a.valid_from, a.event_date) == (D(2026, 6, 10), D(2026, 6, 10))
    assert q.confirmation_count == after["count"]  # no count, no metadata from the June 10 claim
    if race == "retired":
        assert q.active is False and q.event_date is None
    else:
        assert q.active and (q.valid_from, q.event_date) == (D(2026, 6, 9), D(2026, 6, 9))


@pytest.mark.postgres_only
@pytest.mark.parametrize("sim", [0.82, 0.99])
@pytest.mark.usefixtures("own_agent")
async def test_sequential_restatements_on_two_days_store_both_dates(heart, monkeypatch, sim):
    """The control for the race above: June 9 confirms undated Quito, then June 10 is stored beside it."""
    quito = await _restating_quito(heart, monkeypatch, sim)
    assert await _learn(heart, None, QUITO_ONCE_MORE, sim, event_date=D(2026, 6, 9)) == quito
    first = await _learn(heart, None, QUITO_AGAIN, sim, event_date=D(2026, 6, 10))
    async with heart.db.session() as session:
        q, a = await _row(session, quito), await _row(session, first)
    assert first != quito and a.active and a.event_date == D(2026, 6, 10)
    assert q.active and q.event_date == D(2026, 6, 9)


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_failed_confirmation_recheck_keeps_the_input(heart, monkeypatch):
    """The confirmation's row lock fails (a lock timeout, here a failing statement): its savepoint undoes only the
    check and the June 10 restatement is stored as its own claim; Quito is left as it was."""
    quito = await _restating_quito(heart, monkeypatch, 0.99)

    async def failing_lock(session, *ids):
        await session.execute(sa.text("SELECT 1 / 0"))

    monkeypatch.setattr(heart.facts, "_lock_pair", failing_lock)
    first = await _learn(heart, None, QUITO_AGAIN, 0.99, event_date=D(2026, 6, 10))
    async with heart.db.session() as session:
        q, a = await _row(session, quito), await _row(session, first)
    assert first != quito and a.active and a.event_date == D(2026, 6, 10)
    assert q.active and q.event_date is None and q.confirmation_count == 0


def _one_hot(i: int) -> list[float]:
    v = [0.0] * 1536
    v[i] = 1.0
    return v


ITEMS = [f"The {name} report was filed with the regional office." for name in ("harbor", "bridge", "tunnel", "canal")]


@pytest.mark.postgres_only
@pytest.mark.parametrize("kind", ["insert", "confirm"])
@pytest.mark.usefixtures("own_agent")
async def test_two_writers_learning_days_in_opposite_order_both_commit(heart, monkeypatch, kind):
    """Codex round-8 answers, item 2: S off, two transactions of one agent each learn two items, one June 9 then
    June 10, the other June 10 then June 9, synchronized after their first learns. Before, PostgreSQL aborted one
    with 40P01 (its day locks taken in the opposite order), for fresh inserts and for confirmations of four undated
    rows. Now the agent's writers run one at a time: all four dates are committed."""
    _flags(heart, s=False, r2=False, **EXACT)

    async def learn(session, i: int, day: date | None) -> UUID:
        content = ITEMS[i] if day is None or kind == "insert" else ITEMS[i].replace("was filed", "has been filed")
        detail = await heart.learn(
            FactInput(content=content, subject=f"report {i}", source="episode_summarizer", event_date=day),
            session=session,
            precomputed_embedding=_one_hot(100 + i),
        )
        return detail.id

    stored = [await learn(None, i, None) for i in range(4)] if kind == "confirm" else []
    days = [D(2026, 6, 9), D(2026, 6, 10), D(2026, 6, 10), D(2026, 6, 9)]
    firsts = [asyncio.Event(), asyncio.Event()]

    async def writer(n: int) -> list[UUID]:
        async with heart.db.session() as session:
            ids = [await learn(session, 2 * n, days[2 * n])]
            firsts[n].set()
            try:  # serialized, the other writer's first learn waits for this commit
                await asyncio.wait_for(firsts[1 - n].wait(), 2)
            except TimeoutError:
                pass
            ids.append(await learn(session, 2 * n + 1, days[2 * n + 1]))
            await session.commit()
            return ids

    ids = [i for pair in await asyncio.wait_for(asyncio.gather(writer(0), writer(1)), 60) for i in pair]
    if kind == "confirm":
        assert ids == stored
    async with heart.db.session() as session:
        rows = [await _row(session, i) for i in ids]
    assert [(r.active, r.event_date) for r in rows] == [(True, d) for d in days]


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_two_june_10_writers_against_a_changed_target_leave_no_twin(heart, monkeypatch):
    """Quito was dated June 9 by an earlier learn. Two June 10 restatements race: the first is paused after its
    duplicate read while the second runs. Before, both read June 9 Quito and each stored June 10: twins. Now the
    second waits for the first's commit, then reads its June 10 row and confirms it."""
    quito = await _restating_quito(heart, monkeypatch, 0.99)
    assert await _learn(heart, None, QUITO_ONCE_MORE, 0.99, event_date=D(2026, 6, 9)) == quito
    find, second = heart.facts._find_duplicate, []

    async def paused(*args, **kwargs):
        found = await find(*args, **kwargs)
        if not second:  # the first writer only
            racer = _learn(heart, None, UNDATED_QUITO + " Still so.", 0.99, event_date=D(2026, 6, 10))
            second.append(asyncio.create_task(racer))
            await asyncio.wait({second[0]}, timeout=1)  # done at once unless it waits for this writer
        return found

    monkeypatch.setattr(heart.facts, "_find_duplicate", paused)
    first = await asyncio.wait_for(_learn(heart, None, QUITO_AGAIN, 0.99, event_date=D(2026, 6, 10)), 60)
    other = await asyncio.wait_for(second[0], 60)
    live = (Fact.agent_id == heart.facts.agent_id, Fact.active.is_(True), Fact.event_date == D(2026, 6, 10))
    async with heart.db.session() as session:
        june_10 = (await session.scalars(select(Fact.id).where(*live))).all()
    assert first != quito and june_10 == [first] and other == first


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_failed_date_copy_lock_keeps_the_confirmation(heart, monkeypatch):
    """The date copy's row lock fails (a lock timeout or a deadlock's victim, here a failing statement) after the
    confirmation's recheck passed: its savepoint undoes only the copy. Quito is confirmed, still undated; before,
    the whole learn failed."""
    quito = await _restating_quito(heart, monkeypatch, 0.99)
    lock, calls = heart.facts._lock_pair, []

    async def second_lock_fails(session, *ids):
        calls.append(ids)
        if len(calls) == 2:  # the recheck's lock passes, the date copy's fails
            await session.execute(sa.text("SELECT 1 / 0"))
        return await lock(session, *ids)

    monkeypatch.setattr(heart.facts, "_lock_pair", second_lock_fails)
    again = await _learn(heart, None, QUITO_ONCE_MORE, 0.99, event_date=D(2026, 6, 9))
    async with heart.db.session() as session:
        q = await _row(session, quito)
    assert again == quito and len(calls) == 2
    assert q.active and q.event_date is None and q.confirmation_count == 1


async def _plain_fact(heart, content: str, dim: int):
    _flags(heart, s=False, r2=False, **EXACT)
    detail = await heart.learn(
        FactInput(content=content, subject=f"topic {dim}", source="episode_summarizer"),
        precomputed_embedding=_one_hot(dim),
    )
    return detail.id


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_two_concurrent_contradictions_each_lower_the_confidence(heart, monkeypatch):
    """Codex round-9 answers, item 2: the second contradiction read the old row before the agent's lock, waited,
    then wrote 1.0 - 0.2 over the first's 0.8. Now it takes the lock first and reads the row fresh: 0.6."""
    target = await _plain_fact(heart, "The warehouse keeps its spare keys in the front office.", 200)
    find, second = heart.facts._find_duplicate, []

    async def contradict(text: str):
        async with heart.db.session() as s:
            await heart.contradict_fact(target, FactInput(content=text, source="episode_summarizer"), session=s)
            await s.commit()

    async def paused(*args, **kwargs):
        found = await find(*args, **kwargs)
        if not second:  # the first contradiction only, while it holds the lock
            second.append(asyncio.create_task(contradict("The warehouse keeps no spare keys on site at all.")))
            await asyncio.wait({second[0]}, timeout=1)  # it waits for this writer's commit
        return found

    monkeypatch.setattr(heart.facts, "_find_duplicate", paused)
    await asyncio.wait_for(contradict("The warehouse spare keys are kept by the night guard."), 60)
    await asyncio.wait_for(second[0], 60)
    async with heart.db.session() as session:
        assert (await _row(session, target)).confidence == pytest.approx(0.6)


@pytest.mark.postgres_only
@pytest.mark.usefixtures("own_agent")
async def test_a_stale_edit_is_rejected_before_its_replacement_is_written(heart):
    """Codex round-9 answers, item 2: an edit checked the current id while a competing replacement was uncommitted,
    then superseded: two active replacements, the original's pointer overwritten. Now the supersede refreshes the
    target under the agent's lock and raises StaleFactError (409 at REST); one replacement stays."""
    target = await _plain_fact(heart, "The team standup happens every weekday at nine in the morning.", 201)
    first = "The team standup happens every weekday at ten in the morning."
    stale = "The team standup happens every weekday at eleven in the morning."

    async def edit() -> None:
        async with heart.db.session() as s:
            assert (await heart.get_current_fact(target, session=s)).id == target  # the REST check, before the lock
            await heart.supersede_fact(target, FactInput(content=stale, source="user_stated"), session=s)
            await s.commit()

    async with heart.db.session() as competing:
        winner = await heart.supersede_fact(target, FactInput(content=first, source="user_stated"), session=competing)
        task = asyncio.create_task(edit())
        await asyncio.wait({task}, timeout=1)  # checked, now waiting for the agent's lock
        await competing.commit()
    (refused,) = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 60)
    live = (Fact.agent_id == heart.facts.agent_id, Fact.active.is_(True))
    async with heart.db.session() as session:
        contents = (await session.scalars(select(Fact.content).where(*live))).all()
        assert (await _row(session, target)).superseded_by == winner.id
    assert first in contents and stale not in contents
    assert type(refused).__name__ == "StaleFactError"
