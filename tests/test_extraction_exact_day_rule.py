"""Exact-day dates (temporal_exact_day_dates_enabled, under flag W): the prompts store a
date only for an exact day (extraction dates, stage 1).

With the switch off the hashes pin each prompt under every W combination. The baseline
is 88692afa plus the summary instruction to keep a result and its reason together.
With the switch on under W, the summarizer and the enumerative extractor carry the
same rule, and the month/year-to-span wording is gone.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from nous.handlers import EXACT_DAY_DATE_RULE
from nous.handlers.enumerative_extractor import (
    _EXTRACTION_SCHEMA,
    _EXTRACTION_SCHEMA_EXACT_DAYS,
    _EXTRACTION_SCHEMA_INTERVALS,
    _extraction_prompt,
)
from nous.handlers.episode_summarizer import EpisodeSummarizer
from nous.handlers.fact_extractor import _EXTRACT_PROMPT

T0 = datetime(2026, 5, 20, 9, 30, tzinfo=UTC)


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _summary_prompt(**flags) -> str:
    s = EpisodeSummarizer.__new__(EpisodeSummarizer)
    s._settings = SimpleNamespace(
        extraction_input_hardening_enabled=False,
        extraction_coverage_broadened=False,
        episode_open_threads=False,
        **flags,
    )
    return s._build_summary_prompt("T", "", T0)


def test_w_off_prompts_are_byte_identical_to_main():
    on, off = True, False
    assert _sha(_summary_prompt(temporal_extraction_enabled=on, temporal_intervals_enabled=off)) == (
        "e19f1f63e93b15fecd3ad3f4cccdd1cce142302e7e65d89fc00faff655d1966f"
    )
    assert _sha(_summary_prompt(temporal_extraction_enabled=off, temporal_intervals_enabled=off)) == (
        "665dced93db17aa180f2e2137224f0dce2e692b927f60eef41c9ad4725becdd6"
    )
    assert _sha(_extraction_prompt("C", intervals=False, ref_time=T0)) == (
        "9453a54647997bcd409059f504ae3ed35f08968c4a741b4caed20a1958a6db3e"
    )
    assert _sha(json.dumps(_EXTRACTION_SCHEMA, sort_keys=True)) == (
        "b719a76ca6439683687ea350249620115455498bf52a81b230ba0ce3a434255b"
    )
    assert _sha(_EXTRACT_PROMPT) == "c7830e8fcbaa443a672e6af4199820870ecf0ae9ffe562e9f857219a2bb49dbd"
    # The switch does nothing without W.
    for ext in (True, False):
        flags = {"temporal_extraction_enabled": ext, "temporal_intervals_enabled": False}
        assert _summary_prompt(**flags, temporal_exact_day_dates_enabled=True) == _summary_prompt(**flags)


@pytest.mark.parametrize("switch", [False, None], ids=["switch_off", "switch_absent"])
def test_w_prompts_with_the_switch_off_are_byte_identical_to_main(switch):
    extra = {} if switch is None else {"temporal_exact_day_dates_enabled": switch}
    summary = _summary_prompt(temporal_extraction_enabled=True, temporal_intervals_enabled=True, **extra)
    assert _sha(summary) == "470e264470d3da55feb6c9a14bce7d8dda909a0b1398ee51e7413f803fbdd6e9"
    assert _sha(_extraction_prompt("C", intervals=True, ref_time=T0, exact_days=bool(switch))) == (
        "9b6e6502f15d804bacc650123b9036e7dacf4ed3b983a7c78af630fdeb4852f8"
    )
    assert _sha(_extraction_prompt("C", intervals=True, ref_time=None)) == (
        "ae26c3517461ba0cd1f4de66d9078d65f60adc2d0067a3d78165614493b0acbd"
    )
    assert _sha(json.dumps(_EXTRACTION_SCHEMA_INTERVALS, sort_keys=True)) == (
        "61e06d0bc89cdb9f7b2baa050b801b377e5acda2d08d94d863977c52df4f6fed"
    )


@pytest.mark.parametrize(("w", "switch", "exact"), [(True, True, True), (True, False, False), (False, True, False)])
async def test_the_list_extractor_sends_the_exact_day_prompt_only_with_w_and_the_switch(w, switch, exact):
    from unittest.mock import AsyncMock, patch

    from nous.handlers.enumerative_extractor import EnumerativeExtractor

    ext = EnumerativeExtractor.__new__(EnumerativeExtractor)
    ext._llm = None
    ext._settings = SimpleNamespace(
        temporal_extraction_enabled=True,
        temporal_intervals_enabled=w,
        temporal_exact_day_dates_enabled=switch,
        background_model="m",
    )
    with patch("nous.handlers.enumerative_extractor.call_background_llm_structured", AsyncMock()) as call:
        await ext._extract_chunk("C", ref_time=T0)
    kw = call.call_args.kwargs
    assert (EXACT_DAY_DATE_RULE in kw["user_message"]) is exact
    assert (kw["output_schema"] is _EXTRACTION_SCHEMA_EXACT_DAYS) is exact


def test_the_shared_rule_has_no_braces_and_no_month_span():
    assert "{" not in EXACT_DAY_DATE_RULE and "}" not in EXACT_DAY_DATE_RULE
    assert "2024-03-01" not in EXACT_DAY_DATE_RULE and "2024-03-31" not in EXACT_DAY_DATE_RULE


EXACT = {
    "temporal_extraction_enabled": True,
    "temporal_intervals_enabled": True,
    "temporal_exact_day_dates_enabled": True,
}


def _w_prompts() -> list[str]:
    return [
        _summary_prompt(**EXACT),
        _extraction_prompt("C", intervals=True, ref_time=T0, exact_days=True),
        _extraction_prompt("C", intervals=True, ref_time=None, exact_days=True),
    ]


@pytest.mark.parametrize("prompt", _w_prompts(), ids=["summary", "list", "list_no_ref_time"])
def test_w_prompts_carry_the_rule_once_and_no_month_span(prompt):
    assert prompt.count(EXACT_DAY_DATE_RULE) == 1
    low = prompt.lower()
    for old in ("whole span", "2026-02-01", "2026-02-28", "2024-01-01", "not vague: it is a span", "not a single day"):
        assert old not in low


def test_the_rule_contrasts_a_state_start_with_a_one_day_event():
    rule = EXACT_DAY_DATE_RULE
    assert "valid_from only, no valid_to and no event_date" in rule
    assert '"the office moved to Bilbao on 2024-05-12" give valid_from 2024-05-12' in rule
    assert '"the Salta office opened on 2024-04-27" gives valid_from 2024-04-27' in rule
    assert '"we visited Bilbao on 2024-05-12" gives event_date 2024-05-12' in rule


YEARLESS = (
    "A day the text says already happened, written without a year",
    "or the year before when that would put it after the conversation date",
    "No date when there is no conversation date, when the text leaves the year unclear, when the day does not "
    "exist in that year (February 29 outside a leap year), or for a planned or future event written without a year.",
    '"never use the conversation date as a start" does not forbid it',
    # December/January: the year before only for a day after the conversation date
    'With the conversation on 2026-01-05, "I moved to Porto on December 30" gives valid_from 2025-12-30',
    '"we met on January 3" gives event_date 2026-01-03',
)


@pytest.mark.parametrize("field", ["valid_from", "event_date"])
def test_a_february_29_outside_a_leap_year_is_stored_without_a_date(field):
    """Codex round 7: a reply that completes "February 29" with a year that has none abstains in code too (both
    routes read dates through the FactInput validator); a leap year keeps it."""
    from datetime import date

    from nous.heart.schemas import FactInput, date_was_dropped

    raw = {field: "2026-02-29"}
    dropped = FactInput(content="_", **raw)
    assert getattr(dropped, field) is None and date_was_dropped(raw, dropped)
    assert getattr(FactInput(content="_", **{field: "2028-02-29"}), field) == date(2028, 2, 29)


def test_the_yearless_day_rule_reaches_both_prompts_only_with_the_switch():
    """Live gate 2026-12-14 (list-l06, key-4, res-3): "March 9" was dated on some replies and dropped on others."""
    off = [
        _summary_prompt(temporal_extraction_enabled=True, temporal_intervals_enabled=True),
        _extraction_prompt("C", intervals=True, ref_time=T0, exact_days=False),
    ]
    for line in YEARLESS:
        assert all(line in p for p in _w_prompts()), line
        assert not any(line in p for p in off), line
    # F075's "never assume a prior year" would contradict the rule's year before: gone with the switch only
    assert "never assume a prior year" in off[0] and "never assume a prior year" not in _w_prompts()[0]
    assert "a day written without a year: see the rule below" in _w_prompts()[0]


def test_the_w_summary_prompt_has_an_open_state_json_example():
    prompt = _summary_prompt(**EXACT)
    assert '"category": "person", "valid_from": "2024-06-09"}' in prompt
    assert "a single day is\nevent_date alone" not in prompt  # it read as "a state start is an event"
    assert "a one-day event is\nevent_date alone" in prompt


def test_the_w_list_event_date_rules_name_a_one_day_event():
    for ref_time in (T0, None):
        assert "is a one-day event" in _extraction_prompt("C", intervals=True, ref_time=ref_time, exact_days=True)


def test_the_w_list_schema_asks_for_exact_days_only():
    item = _EXTRACTION_SCHEMA_EXACT_DAYS["properties"]["facts"]["items"]["properties"]
    assert "exact day" in item["valid_from"]["description"]
    assert "exact day" in item["event_date"]["description"]
    # The W-off and switch-off schemas keep their own event_date wording.
    for schema in (_EXTRACTION_SCHEMA, _EXTRACTION_SCHEMA_INTERVALS):
        base = schema["properties"]["facts"]["items"]["properties"]
        assert "exact day" not in base["event_date"]["description"]


def test_the_w_list_prompt_formats_a_chunk_with_braces():
    prompt = _extraction_prompt('{"x": {y}} and {0}', intervals=True, ref_time=T0, exact_days=True)
    assert '{"x": {y}} and {0}' in prompt


# ---------------------------------------------------------------------------
# Codex #1067 review 1: a repeated stay in different months, now undated
# ---------------------------------------------------------------------------

FEB = "The user stayed in Lima in February 2026."
MAY = "The user stayed in Lima again in May 2026."


def _exact_days(heart, monkeypatch, *, w: bool = True, switch: bool = True) -> None:
    update = {
        "temporal_extraction_enabled": True,
        "temporal_intervals_enabled": w,
        "temporal_exact_day_dates_enabled": switch,
    }
    monkeypatch.setattr(heart.facts, "_settings", heart.facts._settings.model_copy(update=update))


async def _learn_close_pair(
    heart, session, mock_embeddings, monkeypatch, *, w: bool, spans: bool = False, switch: bool = True
):
    """Learn FEB then MAY, with MAY's embedding at cosine ~0.98 to FEB's (above both dedup thresholds)."""
    from sqlalchemy import text

    from nous.heart.schemas import FactInput

    _exact_days(heart, monkeypatch, w=w, switch=switch)
    real = mock_embeddings.embed

    async def embed(t: str, fail_fast: bool = False) -> list[float]:
        if t != MAY:
            return await real(t)
        base, other = await real(FEB), await real("unrelated")
        mixed = [0.98 * b + 0.2 * o for b, o in zip(base, other, strict=True)]
        norm = sum(x * x for x in mixed) ** 0.5
        return [x / norm for x in mixed]

    monkeypatch.setattr(mock_embeddings, "embed", embed)
    feb = {"valid_from": "2026-02-01", "valid_to": "2026-02-28"} if spans else {}
    may = {"valid_from": "2026-05-01", "valid_to": "2026-05-31"} if spans else {}
    await heart.learn(FactInput(content=FEB, source="fact_extractor", **feb), session=session)
    await heart.learn(FactInput(content=MAY, source="fact_extractor", **may), session=session)
    rows = await session.execute(
        text("SELECT content FROM heart.facts WHERE content IN (:a, :b) AND active ORDER BY content"),
        {"a": FEB, "b": MAY},
    )
    return [r.content for r in rows]


@pytest.mark.postgres_only
@pytest.mark.parametrize("spans", [True, False], ids=["month_spans", "undated"])
async def test_two_stays_in_different_months_both_survive_native_dedup_under_w(
    heart, session, mock_embeddings, monkeypatch, spans
):
    assert await _learn_close_pair(heart, session, mock_embeddings, monkeypatch, w=True, spans=spans) == [MAY, FEB]


@pytest.mark.postgres_only
@pytest.mark.parametrize(("w", "switch"), [(False, True), (True, False)], ids=["w_off", "switch_off"])
async def test_with_w_or_the_switch_off_native_dedup_is_main(heart, session, mock_embeddings, monkeypatch, w, switch):
    assert await _learn_close_pair(heart, session, mock_embeddings, monkeypatch, w=w, switch=switch) == [FEB]


@pytest.mark.parametrize(
    ("w", "switch"), [(True, True), (False, True), (True, False)], ids=["on", "w_off", "switch_off"]
)
async def test_leg1_keeps_a_stay_in_another_month_under_w(w, switch):
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from nous.handlers.fact_extractor import FactExtractor

    hit = SimpleNamespace(id=uuid4(), content=FEB, score=0.99, event_date=None, valid_from=None, valid_to=None)
    heart = MagicMock()
    heart.find_similar_facts = AsyncMock(return_value=[hit])
    settings = SimpleNamespace(
        fact_dedup_tiebreaker_enabled=False,
        fact_dedup_threshold=0.92,
        temporal_extraction_enabled=True,
        temporal_intervals_enabled=w,
        temporal_exact_day_dates_enabled=switch,
    )
    ext = FactExtractor(heart=heart, settings=settings, bus=None, llm_client=None, dedup_via_search=True)
    canonical, _ = await ext._resolve_dedup(MAY, None, None, None)
    assert canonical == (None if w and switch else hit.id)


@pytest.mark.parametrize(
    ("a", "b", "different"),
    [
        ("in February 2026", "again in May 2026", True),
        ("in Feb 2026", "in February 2026", False),
        ("in Sept. 2025", "in September 2025", False),
        ("in February 2026", "in 2026", False),  # a year holds its months
        ("in March 2024", "in March 2025", True),
        ("in 2018", "in 2019", True),
        ("in February 2026", "in Lima", False),  # one side names no period
        # Amounts and bare numbers are not years.
        ("paid USD 2026", "paid USD 2025", False),
        ("the marketing 2026 plan", "the May 2026 plan", False),
        # A range is one interval, never separate dates.
        ("in February\u2013May 2026", "in March 2026", False),
        ("in February-May 2026", "in March 2026", False),
        ("from 2024 to 2025", "in 2026", False),
        # Fiscal and ISO-month periods; fiscal compares only with fiscal.
        ("revenue for FY2024", "revenue for FY2025", True),
        ("revenue for fiscal year 2024", "revenue for FY2024", False),
        ("revenue in FY2024", "revenue in 2025", False),
        ("closed 2026-02", "closed 2026-05", True),
        ("closed 2026-02-14", "closed in February 2026", False),  # a day counts as its month
        ("visited Lima on 2026-09-10", "stayed in Lima in February 2026", True),
        ("stayed 2026-02 to 2026-05", "stayed 2026-03", False),  # an ISO range is one interval
        ("stayed 2026-02-01 to 2026-05-31", "stayed in March 2026", False),
        # Months win over an incidental shared year.
        ("met in February 2026 to plan the trip in 2027", "met in May 2026 to plan the trip in 2027", True),
        # State starts abstain: a changed start still needs correction handling.
        ("since 2018", "since 2019", False),
        ("since early May 2025", "since early March 2026", False),
        ("in May 2024", "since March 2024", False),
        ("from May 2025 the office is in Bilbao", "in March 2026", False),
        ("the office moved to Bilbao in May 2025", "the office moved to Bilbao in March 2026", False),
        ("flew from Lima in February 2026", "flew from Lima in May 2026", True),  # "from" a place is no start
    ],
)
def test_name_different_periods(a, b, different):
    from nous.heart.temporal import name_different_periods

    assert name_different_periods(a, b) is different
    assert name_different_periods(b, a) is different


# Codex #1067 review: an undated month fact now competes in the stable pool. Budgets unchanged
# (legacy 5, broadened 15); these count what overflows at each cap so a change is visible.
@pytest.mark.parametrize("feb_first", [False, True], ids=["feb_last", "feb_first"])
@pytest.mark.parametrize(("broadened", "cap"), [(False, 5), (True, 15)], ids=["cap_5", "cap_15"])
def test_stable_pool_overflow_at_its_cap(broadened, cap, feb_first):
    from nous.handlers import cap_candidate_facts

    profile = [{"content": f"The user prefers editor {i}.", "category": "preference"} for i in range(cap)]
    undated = {"content": FEB, "category": "person"}
    span = {**undated, "valid_from": "2026-02-01", "valid_to": "2026-02-28"}
    settings = SimpleNamespace(
        temporal_intervals_enabled=True, extraction_coverage_broadened=broadened, candidate_facts_stable_limit=15
    )

    def overflow(feb: dict) -> tuple[int, int]:
        candidates = [feb, *profile] if feb_first else [*profile, feb]
        kept = cap_candidate_facts(candidates, settings)
        return len(candidates) - len(kept), sum(p not in kept for p in profile)

    assert overflow(span) == (0, 0)  # before: a month was a span, in the dated pool
    # Now one fact overflows: the stay itself when it comes last, an unrelated profile fact when it comes first.
    assert overflow(undated) == (1, 1 if feb_first else 0)
    assert cap_candidate_facts(profile[:-1] + [undated], settings) == profile[:-1] + [undated]  # under the cap: none


def test_structured_dates_win_over_the_text():
    from datetime import date

    from nous.heart.temporal import Interval, name_different_periods

    feb, may = Interval(date(2026, 2, 1), None), Interval(date(2026, 5, 1), None)
    assert name_different_periods("in February 2026", "in May 2026", feb, may) is False  # intervals decide
    assert name_different_periods("in February 2026", "in May 2026", Interval(None, None), may) is True


def test_an_undated_text_period_against_the_other_facts_structured_dates():
    from datetime import date

    from nous.heart.temporal import Interval, name_different_periods

    stay, undated = "The user stayed in Lima in February 2026.", Interval(None, None)
    move = "The office moved to Lima on 2026-05-12."
    assert name_different_periods(stay, move, undated, Interval(date(2026, 5, 12), None)) is True
    assert name_different_periods(move, stay, Interval(date(2026, 5, 12), None), undated) is True
    # A state from January 15 covers February: no proof.
    assert name_different_periods(stay, move, undated, Interval(date(2026, 1, 15), None)) is False
    assert name_different_periods(stay, "x", undated, Interval(date(2026, 9, 10), date(2026, 9, 10))) is True


STAY = "The user stayed in Lima in February 2026."
MOVE = "The office moved to Lima on 2026-05-12."


@pytest.mark.postgres_only
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
async def test_a_stay_and_a_later_move_stay_separate_with_their_own_dates(
    heart, session, mock_embeddings, monkeypatch, switch
):
    """Replay loss 2: the undated stay absorbed a move and took its valid_from (still so with the switch off)."""
    from datetime import date

    from sqlalchemy import text

    from nous.heart.schemas import FactInput

    _exact_days(heart, monkeypatch, switch=switch)
    real = mock_embeddings.embed

    async def embed(t: str, fail_fast: bool = False) -> list[float]:
        if t != MOVE:
            return await real(t)
        base, other = await real(STAY), await real("unrelated")
        mixed = [0.98 * b + 0.2 * o for b, o in zip(base, other, strict=True)]
        norm = sum(x * x for x in mixed) ** 0.5
        return [x / norm for x in mixed]

    monkeypatch.setattr(mock_embeddings, "embed", embed)
    stay = await heart.learn(FactInput(content=STAY, source="fact_extractor"), session=session)
    move = await heart.learn(FactInput(content=MOVE, source="fact_extractor", valid_from="2026-05-12"), session=session)
    if not switch:  # main: the move folds into the stay and stamps its start onto it
        row = (await session.execute(text("SELECT valid_from FROM heart.facts WHERE id = :a"), {"a": stay.id})).one()
        assert move.id == stay.id and row.valid_from == date(2026, 5, 12)
        return
    assert move.id != stay.id
    rows = {
        r.content: r
        for r in await session.execute(
            text("SELECT content, valid_from, valid_to, active FROM heart.facts WHERE id IN (:a, :b)"),
            {"a": stay.id, "b": move.id},
        )
    }
    assert rows[STAY].active and (rows[STAY].valid_from, rows[STAY].valid_to) == (None, None)
    assert rows[MOVE].active and (rows[MOVE].valid_from, rows[MOVE].valid_to) == (date(2026, 5, 12), None)

    # The stamping itself, reached directly: refused for the move, kept for an input with no proof.
    from nous.storage.models import Fact

    dupe = await session.get(Fact, stay.id)
    await heart.facts._confirm_duplicate(dupe, FactInput(content=MOVE, valid_from="2026-05-12"), session)
    assert dupe.valid_from is None
    await heart.facts._confirm_duplicate(dupe, FactInput(content=MOVE, valid_from="2026-01-15"), session)
    assert dupe.valid_from == date(2026, 1, 15)


# ---------------------------------------------------------------------------
# Codex 536b7b3f review: one effective check; the switch alone (W off) is main
# ---------------------------------------------------------------------------

BILBAO = "The user has lived in Bilbao since June 9, 2024."  # the exact-day block's scripted example


@pytest.mark.parametrize(
    ("extraction", "w", "dropped"),
    [(True, True, True), (True, False, False), (False, True, False)],
    ids=["all_on", "w_off", "extraction_off"],
)
async def test_the_echo_guard_takes_the_exact_day_block_only_under_the_effective_check(
    monkeypatch, extraction, w, dropped
):
    """Codex repro: hardening on, W off, switch on dropped a real Bilbao fact as an echo of a block never sent."""
    import json as _json

    from nous.handlers.episode_summarizer import EpisodeSummarizer

    s = EpisodeSummarizer.__new__(EpisodeSummarizer)
    s._settings = SimpleNamespace(
        background_model="m",
        episode_summary_max_tokens=0,
        extraction_coverage_broadened=False,
        episode_open_threads=False,
        extraction_input_hardening_enabled=True,
        temporal_extraction_enabled=extraction,
        temporal_intervals_enabled=w,
        temporal_exact_day_dates_enabled=True,
    )
    s._llm = None
    fact = {"subject": "Bilbao residence", "content": BILBAO}

    async def fake_llm(*_a, **_kw):
        return _json.dumps({"title": "T", "summary": "S", "candidate_facts": [fact]})

    monkeypatch.setattr("nous.handlers.episode_summarizer.call_background_llm", fake_llm)
    result = await s._summarize_single("User: hello", "")
    assert result["candidate_facts"] == ([] if dropped else [fact])


@pytest.mark.parametrize(
    "flags",
    [
        {"temporal_extraction_enabled": True, "temporal_intervals_enabled": False},
        {"temporal_extraction_enabled": False, "temporal_intervals_enabled": True},
    ],
    ids=["w_off", "extraction_off"],
)
def test_every_reader_of_the_switch_goes_through_the_one_check(flags):
    from unittest.mock import MagicMock

    from nous.handlers.enumerative_extractor import EnumerativeExtractor
    from nous.handlers.fact_extractor import FactExtractor
    from nous.heart.facts import FactManager
    from nous.heart.temporal import exact_day_dates_on

    settings = SimpleNamespace(**flags, temporal_exact_day_dates_enabled=True)
    assert exact_day_dates_on(settings) is False
    assert exact_day_dates_on(
        SimpleNamespace(**{**flags, **dict.fromkeys(flags, True)}, temporal_exact_day_dates_enabled=True)
    )
    ext = EnumerativeExtractor.__new__(EnumerativeExtractor)
    ext._settings = settings
    fx = FactExtractor(heart=MagicMock(), settings=settings, bus=None, llm_client=None)
    fm = FactManager.__new__(FactManager)
    fm._settings = settings
    assert not ext._exact_days_on() and not fx._exact_days_on() and not fm._exact_days_on()
    assert fm.periods_differ("in February 2026", "in May 2026") is False


def test_the_sleep_cooldown_and_the_summarizer_read_the_one_check():
    import inspect

    from nous.handlers import episode_summarizer, sleep_handler

    for mod in (episode_summarizer, sleep_handler):
        src = inspect.getsource(mod)
        assert "exact_day_dates_on(" in src
        assert '"temporal_exact_day_dates_enabled"' not in src, mod.__name__
