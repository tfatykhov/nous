"""Flag W prompts store a date only for an exact day (extraction dates, stage 1).

With W off every extraction prompt is byte-identical to main at 88692afa (hashes
below were computed there with these same inputs). With W on, the summarizer and
the enumerative extractor carry the one shared rule, and the month/year-to-span
wording is gone.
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
        "4ef7e1981e96dc4ff30e091eab83f812423a6f3b37857da790dda35e6190051f"
    )
    assert _sha(_summary_prompt(temporal_extraction_enabled=off, temporal_intervals_enabled=off)) == (
        "b487b8d6bd10652be7e8721a0ed6938f18ce8dc1b75f75f7dda385b1d260dee8"
    )
    assert _sha(_extraction_prompt("C", intervals=False, ref_time=T0)) == (
        "9453a54647997bcd409059f504ae3ed35f08968c4a741b4caed20a1958a6db3e"
    )
    assert _sha(json.dumps(_EXTRACTION_SCHEMA, sort_keys=True)) == (
        "b719a76ca6439683687ea350249620115455498bf52a81b230ba0ce3a434255b"
    )
    assert _sha(_EXTRACT_PROMPT) == "c7830e8fcbaa443a672e6af4199820870ecf0ae9ffe562e9f857219a2bb49dbd"


def test_the_shared_rule_has_no_braces_and_no_month_span():
    assert "{" not in EXACT_DAY_DATE_RULE and "}" not in EXACT_DAY_DATE_RULE
    assert "2024-03-01" not in EXACT_DAY_DATE_RULE and "2024-03-31" not in EXACT_DAY_DATE_RULE


def _w_prompts() -> list[str]:
    return [
        _summary_prompt(temporal_extraction_enabled=True, temporal_intervals_enabled=True),
        _extraction_prompt("C", intervals=True, ref_time=T0),
        _extraction_prompt("C", intervals=True, ref_time=None),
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


def test_the_w_summary_prompt_has_an_open_state_json_example():
    prompt = _summary_prompt(temporal_extraction_enabled=True, temporal_intervals_enabled=True)
    assert '"category": "person", "valid_from": "2024-06-09"}' in prompt
    assert "a single day is\nevent_date alone" not in prompt  # it read as "a state start is an event"
    assert "a one-day event is\nevent_date alone" in prompt


def test_the_w_list_event_date_rules_name_a_one_day_event():
    for ref_time in (T0, None):
        assert "is a one-day event" in _extraction_prompt("C", intervals=True, ref_time=ref_time)


def test_the_w_list_schema_asks_for_exact_days_only():
    item = _EXTRACTION_SCHEMA_INTERVALS["properties"]["facts"]["items"]["properties"]
    assert "exact day" in item["valid_from"]["description"]
    assert "exact day" in item["event_date"]["description"]
    # The W-off schema keeps its own event_date wording.
    base = _EXTRACTION_SCHEMA["properties"]["facts"]["items"]["properties"]
    assert "exact day" not in base["event_date"]["description"]


def test_the_w_list_prompt_formats_a_chunk_with_braces():
    prompt = _extraction_prompt('{"x": {y}} and {0}', intervals=True, ref_time=T0)
    assert '{"x": {y}} and {0}' in prompt


# ---------------------------------------------------------------------------
# Codex #1067 review 1: a repeated stay in different months, now undated
# ---------------------------------------------------------------------------

FEB = "The user stayed in Lima in February 2026."
MAY = "The user stayed in Lima again in May 2026."


async def _learn_close_pair(heart, session, mock_embeddings, monkeypatch, *, w: bool, spans: bool = False):
    """Learn FEB then MAY, with MAY's embedding at cosine ~0.98 to FEB's (above both dedup thresholds)."""
    from sqlalchemy import text

    from nous.heart.schemas import FactInput

    monkeypatch.setattr(
        heart.facts, "_settings", heart.facts._settings.model_copy(update={"temporal_intervals_enabled": w})
    )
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
async def test_with_w_off_native_dedup_is_unchanged(heart, session, mock_embeddings, monkeypatch):
    assert await _learn_close_pair(heart, session, mock_embeddings, monkeypatch, w=False) == [FEB]


@pytest.mark.parametrize("w", [True, False], ids=["w_on", "w_off"])
async def test_leg1_keeps_a_stay_in_another_month_under_w(w):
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
    )
    ext = FactExtractor(heart=heart, settings=settings, bus=None, llm_client=None, dedup_via_search=True)
    canonical, _ = await ext._resolve_dedup(MAY, None, None, None)
    assert canonical == (None if w else hit.id)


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
async def test_a_stay_and_a_later_move_stay_separate_with_their_own_dates(heart, session, mock_embeddings, monkeypatch):
    """Replay loss 2: the undated stay absorbed a move and took its valid_from."""
    from datetime import date

    from sqlalchemy import text

    from nous.heart.schemas import FactInput

    monkeypatch.setattr(
        heart.facts, "_settings", heart.facts._settings.model_copy(update={"temporal_intervals_enabled": True})
    )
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
