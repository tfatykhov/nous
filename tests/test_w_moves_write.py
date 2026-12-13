"""Exact-day dates (#1067), write path: moves are not folded into each other (Codex loss 1).

With the switch on, two facts with different structured starts are never confirmed as one
another's duplicate, and a one-day event or an undated month stay beside a span is a separate
fact, never judged against it. A judged UPDATE between two starts keeps both (under S the earlier
is closed the day before the later starts); a judged CONTRADICTION is a corrected start, the
later statement replaces the other with lineage. With the switch off the write path is main's.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from nous.heart.schemas import FactInput
from nous.heart.temporal import Interval, compare_assertions, one_interval
from nous.storage.models import Fact
from tests.test_temporal_supersession import (
    CONTRADICTION,
    EXACT,
    MAIN,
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


@pytest.mark.postgres_only
@pytest.mark.parametrize("keys", [False, True], ids=["subject", "keyed"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.usefixtures("own_agent")
async def test_a_corrected_start_replaces_the_first_with_lineage(heart, monkeypatch, s, keys):
    """The classifier's CONTRADICTION is the correction verdict: no June 2-8 residence before a second one.
    Two commits, so statement order is known (one transaction gives both rows the same learned_at)."""
    _setup(heart, monkeypatch, s=s, keys=keys, verdict=CONTRADICTION)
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
@pytest.mark.parametrize(
    ("verdict", "first", "second"),
    [
        (UPDATE_NEW, (QUITO, D(2026, 1, 15)), (BOGOTA, D(2026, 7, 1))),
        (CONTRADICTION, (JUNE_9, D(2026, 6, 9)), (JUNE_2, D(2026, 6, 2))),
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
    verdict = CONTRADICTION if correction else UPDATE_NEW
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
