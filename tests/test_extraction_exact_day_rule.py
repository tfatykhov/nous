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
