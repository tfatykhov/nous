"""Exact-day dates (#1067), W5: one displacement check (``temporal.displaces``) before every automatic deactivation
of a dated row. With the switch on, only a validated CORRECTION or, under S, a later-starting state in the same keyed
slot may displace a dated row; every other path keeps both. With the switch off every path is main's.
Also F031's MERGE text check keeps signs, the refusal cooldown, and F027's relative time words."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nous.heart.schemas import FactInput
from nous.heart.temporal import Interval, merge_safe_members
from nous.storage.models import Fact
from tests.test_temporal_supersession import (
    EXACT,
    LISBON_FROM,
    MAIN,
    QUITO_LIMA,
    UPDATE_NEW,
    T,
    _f031_pass,
    _flags,
    _row,
    _stored,
    _vec,
    own_agent,  # noqa: F401 (fixture, used by name)
)
from tests.test_w_moves_write import _setup

D = date
LIMA_CLOSED = "The office was in Lima from 2026-04-01 to 2026-06-30."
QUITO_OPEN = "The office moved to Quito on 2026-04-01."
APR, JUN_30, JUL = D(2026, 4, 1), D(2026, 6, 30), D(2026, 7, 1)


def _f(start, end=None, key=("office", "location")):
    return SimpleNamespace(valid_from=start, valid_to=end, event_date=None, subject_key=key[0], attribute_key=key[1])


@pytest.mark.parametrize(
    ("old", "new", "moves_on", "expected"),
    [
        (_f(APR), _f(JUL), True, True),  # the legal move
        (_f(APR, JUN_30), _f(JUL), True, True),  # already closed
        (_f(APR), _f(JUL), False, False),  # S off
        (_f(APR), _f(APR), True, False),  # equal starts
        (_f(JUL), _f(APR), True, False),  # earlier start
        (_f(APR), _f(JUL, key=(None, None)), True, False),  # not one keyed slot
        (_f(APR, key=(None, None)), _f(JUL, key=(None, None)), True, False),  # two missing keys are not a slot
        (_f(APR), _f(JUL, JUL), True, False),  # a one-day event is not a state
        (_f(APR), Interval(None, None), True, False),  # undated
        (_f(APR, D(2026, 3, 1)), _f(JUL), True, False),  # inverted
    ],
)
def test_displaces(old, new, moves_on, expected):
    from nous.heart.temporal import displaces

    assert displaces(old, new, corrected=False, moves_on=moves_on) is expected
    assert displaces(old, new, corrected=True, moves_on=moves_on) is True


async def _learn(heart, session, content, sim, subject, keys=False, **dates):
    slot = {"subject_key": "office", "attribute_key": "location"} if keys else {}
    detail = await heart.learn(
        FactInput(content=content, subject=subject, source="user_stated", **slot, **dates),
        session=session,
        precomputed_embedding=_vec(sim),
    )
    return detail.id


async def _both(session, a, b):
    return await _row(session, a), await _row(session, b)


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_the_band_path_keeps_a_closed_row_beside_a_same_start_claim(heart, session, monkeypatch, switch, s):
    """Codex: cosine 0.90, dedup 0.85, a scripted UPDATE retired the closed Lima row for the open Quito claim."""
    _setup(heart, monkeypatch, s=s, switch=switch)
    _flags(heart, s=s, r2=False, fact_native_cosine_threshold=0.85, **(EXACT if switch else MAIN))
    monkeypatch.setattr(heart.facts, "_band_budget_ok", lambda: True)
    lima = await _learn(heart, session, LIMA_CLOSED, 1.0, "unknown", valid_from=APR, valid_to=JUN_30)
    quito = await _learn(heart, session, QUITO_OPEN, 0.9, "unknown", valid_from=APR)
    old, new = await _both(session, lima, quito)
    assert new.active
    if switch:
        assert old.active and old.superseded_by is None and (old.valid_from, old.valid_to) == (APR, JUN_30)
    else:
        assert old.active is False and old.superseded_by == quito


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_the_contradiction_scan_keeps_an_equal_interval_on_a_generic_update(
    heart, session, monkeypatch, switch, s
):
    """No dedup (0.99), no subject resolver, cosine 0.90, equal open starts: a generic UPDATE/new retired the old."""
    _setup(heart, monkeypatch, s=s, switch=switch)
    _flags(heart, s=s, r2=False, fact_native_cosine_threshold=0.99, **(EXACT if switch else MAIN))
    lima = await _learn(heart, session, "The office moved to Lima on 2026-04-01.", 1.0, "unknown", valid_from=APR)
    quito = await _learn(heart, session, QUITO_OPEN, 0.9, "unknown", valid_from=APR)
    old, new = await _both(session, lima, quito)
    assert new.active
    assert old.active is switch
    assert (old.superseded_by is None) is switch


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_an_unjudged_subject_replacement_keeps_an_equal_interval(heart, session, monkeypatch, switch, s):
    """Subject path, cosine 0.97 (> 0.95, never judged), equal starts: the new row replaced the old one unjudged."""
    cls = _setup(heart, monkeypatch, s=s, switch=switch)
    _flags(heart, s=s, r2=False, fact_native_cosine_threshold=0.99, **(EXACT if switch else MAIN))
    lima = await _learn(heart, session, "The office moved to Lima on 2026-04-01.", 1.0, "office", valid_from=APR)
    quito = await _learn(heart, session, QUITO_OPEN, 0.97, "office", valid_from=APR)
    old, new = await _both(session, lima, quito)
    assert new.active and cls.await_count == 0
    assert old.active is switch
    assert (old.superseded_by is None) is switch


@pytest.mark.postgres_only
@pytest.mark.parametrize("verdict", ["update", "contradiction"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_the_keyed_sweep_keeps_equal_starts(heart, own_agent, monkeypatch, switch, s, verdict):  # noqa: F811
    """Codex: an equal-start keyed sweep replaced a row. On, both stay (a contradiction flagged); off, main's."""
    _flags(heart, s=s, r2=True, **(EXACT if switch else MAIN))
    monkeypatch.setattr(heart.facts, "_llm", object())
    relation = UPDATE_NEW if verdict == "update" else {**UPDATE_NEW, "relation": "CONTRADICTION"}
    monkeypatch.setattr(heart.facts, "_classify_fact_pair", AsyncMock(return_value=relation))
    monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: True)
    a = await _stored(heart, own_agent, "Tim lives in Quito.", T, valid_from=LISBON_FROM)
    b = await _stored(heart, own_agent, "Tim lives in Lima.", T.replace(hour=T.hour + 1), valid_from=LISBON_FROM)
    replaced = await heart.facts.resolve_key_conflict_pair(a.id, b.id, a.content, b.content)
    async with heart.db.session() as sess:
        old, new = await sess.get(Fact, a.id), await sess.get(Fact, b.id)
    assert replaced is not switch
    assert new.active and old.active is switch
    if switch and verdict == "contradiction":
        assert new.contradiction_of == a.id


@pytest.mark.postgres_only
async def test_the_legal_move_still_closes(heart, session, monkeypatch):
    """S on, one keyed slot, a later start judged an UPDATE: the earlier state is closed the day before, both kept."""
    _setup(heart, monkeypatch, s=True, keys=True)
    lima = await _learn(heart, session, "The office moved to Lima on 2026-04-01.", 1.0, "office", True, valid_from=APR)
    quito = await _learn(
        heart, session, "The office moved to Quito on 2026-07-01.", 0.9, "office", True, valid_from=JUL
    )
    old, new = await _both(session, lima, quito)
    assert old.active and (old.valid_from, old.valid_to) == (APR, JUN_30)
    assert new.active and new.valid_to is None


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_f031_never_merges_opposite_signs(heart, own_agent, monkeypatch, switch):  # noqa: F811
    _flags(heart, s=False, **(EXACT if switch else MAIN))
    rows = [
        ("Tim's rent changed +5% in 2024.", {"valid_from": LISBON_FROM}),
        ("Tim's rent changed -5% in 2024.", {"valid_from": LISBON_FROM}),
    ]
    active, judged = await _f031_pass(heart, own_agent, monkeypatch, "MERGE", rows)
    assert judged == 1
    assert active == ([True, True] if switch else [False, False])


def test_f031_merge_text_keeps_numbers_signs_and_currency():
    from nous.heart.facts import _claim_tokens

    assert _claim_tokens("Rent rose +5%.") != _claim_tokens("Rent rose -5%.")
    assert _claim_tokens("It costs $5.50") != _claim_tokens("It costs 5.50")
    assert _claim_tokens("It costs $5.50") != _claim_tokens("It costs $550")
    assert _claim_tokens("It costs 5\u20ac") != _claim_tokens("It costs 5$")
    assert _claim_tokens("Tim lives in Paris.") == _claim_tokens("tim lives in  Paris")


@pytest.mark.postgres_only
async def test_f031_does_not_judge_an_unchanged_refused_pair_again(heart, own_agent, monkeypatch):  # noqa: F811
    """A judged SUPERSEDE refused on dates is not judged again next cycle while the pair is unchanged."""
    from nous.handlers.sleep_handler import SleepHandler

    _flags(heart, s=False, **EXACT)
    active, judged = await _f031_pass(heart, own_agent, monkeypatch, "SUPERSEDE_A", QUITO_LIMA)
    assert judged == 1 and active == [True, True]
    llm = AsyncMock(return_value={"action": "SUPERSEDE_A", "confidence": 0.99, "reason": "stub"})
    monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", llm)
    saved, heart.agent_id = heart.agent_id, own_agent
    try:
        handler = SleepHandler(AsyncMock(), heart, heart.facts._settings, AsyncMock(), llm_client=object())
        assert await handler._phase_resolve_contradictions({}) is True
    finally:
        heart.agent_id = saved
    assert llm.await_count == 0


@pytest.mark.parametrize(
    "text",
    [
        "Tim visited Lima last Thursday.",
        "Tim met Ana yesterday.",
        "Tim flies to Lima next week.",
        "Tim was in Lima two years ago.",
        "Tim recently visited Lima.",
        "Tim is in Lima today.",
        "Tim flies to Lima tomorrow.",
        "Tim is in Lima this month.",
    ],
)
def test_f027_relative_time_is_not_stable(text):
    stable = [
        SimpleNamespace(valid_from=None, valid_to=None, event_date=None, content=f"Tim likes tea {i}.") for i in "ab"
    ]
    timed = SimpleNamespace(valid_from=None, valid_to=None, event_date=None, content=text)
    assert merge_safe_members([*stable, timed]) == stable


@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_an_updates_line_never_displaces_a_dated_fact(switch):
    """Sleep's UPDATES: prefix superseded its best match with an undated line, whatever the match's dates."""
    from unittest.mock import MagicMock
    from uuid import uuid4

    from nous.handlers.sleep_handler import SleepHandler
    from nous.heart.facts import FactManager

    match = SimpleNamespace(
        id=uuid4(),
        content="The office moved to Lima on 2026-04-01.",
        category="technical",
        subject="office",
        score=0.95,
        valid_from=APR,
        valid_to=None,
        event_date=None,
    )
    settings = SimpleNamespace(**(EXACT if switch else MAIN))
    heart = AsyncMock()
    heart.facts = FactManager.__new__(FactManager)
    heart.facts._settings = settings
    heart.find_similar_facts = AsyncMock(return_value=[match])
    heart.supersede_fact = AsyncMock()
    heart.learn = AsyncMock(return_value=MagicMock())
    handler = SleepHandler(AsyncMock(), heart, settings, MagicMock(), llm_client=None)
    ok = await handler._handle_updates_prefix(
        "UPDATES: The office is in Lima",
        {"content": "The office is in Quito.", "category": "technical"},
        {"facts_created": 0},
    )
    assert ok is True
    assert heart.supersede_fact.await_count == (0 if switch else 1)
    assert heart.learn.await_count == (1 if switch else 0)
    if switch:  # Codex #1070: the kept match is excluded, so dedup cannot fold the update into it
        assert heart.learn.await_args.kwargs["exclude_ids"] == [match.id]


async def test_the_band_action_itself_never_retires_a_dated_row():
    """Direct: whatever reaches the band action, an UPDATE never retires a dated row with equal starts."""
    from nous.heart.facts import FactManager

    fm = FactManager.__new__(FactManager)
    fm._settings = SimpleNamespace(**EXACT, temporal_supersession_enabled=True)
    dupe = Fact(content=LIMA_CLOSED, valid_from=APR, valid_to=JUN_30, active=True)
    new = Fact(content=QUITO_OPEN, valid_from=APR, active=True)
    assert await fm._apply_band_action(new, dupe, "supersede_old", 0.9, session=None) is None
    assert dupe.active and dupe.superseded_by is None and (dupe.valid_from, dupe.valid_to) == (APR, JUN_30)


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
async def test_a_refused_sweep_pair_is_not_judged_again_until_it_changes(heart, own_agent, monkeypatch, s):  # noqa: F811
    """A keyed sweep pair refused by displaces() after judgment is cached: the next sweep makes no classifier call.
    An S flip or an edit makes it eligible again; with the switch off the cache is ignored (main's)."""
    _flags(heart, s=s, r2=True, **EXACT)
    monkeypatch.setattr(heart.facts, "_llm", object())
    cls = AsyncMock(return_value=UPDATE_NEW)
    monkeypatch.setattr(heart.facts, "_classify_fact_pair", cls)
    monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: True)
    a = await _stored(heart, own_agent, "Tim lives in Quito.", T, valid_from=LISBON_FROM)
    b = await _stored(heart, own_agent, "Tim lives in Lima.", T.replace(hour=1), valid_from=LISBON_FROM)

    async def sweep(c2: str = b.content) -> bool:
        return await heart.facts.resolve_key_conflict_pair(a.id, b.id, a.content, c2)

    assert await sweep() is False and cls.await_count == 1
    assert await sweep() is False and cls.await_count == 1  # cached
    _flags(heart, s=not s, r2=True, **EXACT)
    assert await sweep() is False and cls.await_count == 2  # S flipped: judged again
    _flags(heart, s=s, r2=True, **EXACT)
    assert await sweep() is False and cls.await_count == 2
    async with heart.db.session() as sess:
        (await sess.get(Fact, b.id)).content = "Tim lives in Lima, Peru."
        await sess.commit()
    assert await sweep("Tim lives in Lima, Peru.") is False and cls.await_count == 3  # edited: judged again
    _flags(heart, s=s, r2=True, **MAIN)
    assert await sweep("Tim lives in Lima, Peru.") is True and cls.await_count == 4  # switch off: main's
