"""The extraction-dates eval runner (nous_eval/handlers/extraction_dates.py): its verdicts,
and one dry run through the real handlers with the scripted model. No database, no API."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from nous_eval.handlers import extraction_dates as ed

SAMPLE = Path(__file__).parent / "fixtures" / "extraction_dates" / "sample_cases.json"
STATE = {"match": "Riga", "kind": "open_state", "valid_from": "2026-05-12", "valid_to": None, "event_date": None}
POINT = {"match": "Riga", "kind": "point_event", "valid_from": None, "valid_to": None, "event_date": "2026-05-12"}
UNDATED = {"match": "Riga", "kind": "undated", "valid_from": None, "valid_to": None, "event_date": None}


def _fact(**dates):
    return {"route": "summary", "content": "The office is in Riga.", "event_date": None, "valid_from": None,
            "valid_to": None, "mentioned_at": "2026-04-20T15:00:00+00:00", **dates}


@pytest.mark.parametrize(
    ("gold", "fact", "verdict"),
    [
        (STATE, _fact(valid_from="2026-05-12"), "exact"),
        (STATE, _fact(), "missing"),
        (STATE, _fact(valid_from="2026-05-01", valid_to="2026-05-31"), "wrong"),
        (STATE, _fact(event_date="2026-05-12"), "wrong"),
        (UNDATED, _fact(valid_from="2026-04-20"), "invented"),
        (UNDATED, _fact(), "exact"),
        (POINT, _fact(valid_from="2026-05-12"), "point_as_state"),
        # FactInput stores a point as event_date plus a one-day interval: still exact.
        (POINT, _fact(event_date="2026-05-12", valid_from="2026-05-12", valid_to="2026-05-12"), "exact"),
    ],
)
def test_fact_verdict(gold, fact, verdict):
    assert ed.fact_verdict(gold, fact) == verdict


def test_mentioned_at_is_not_a_date():
    assert ed.fact_verdict(STATE, _fact(mentioned_at="2026-05-12T00:00:00+00:00")) == "missing"


def test_gold_verdict_priorities():
    assert ed.gold_verdict(STATE, []) == "not_found"
    assert ed.gold_verdict(STATE, [_fact(), _fact(valid_from="2026-05-12")]) == "exact"
    assert ed.gold_verdict(UNDATED, [_fact(), _fact(event_date="2026-04-20")]) == "invented"
    rows = ed.score_case([STATE], [_fact(valid_from="2026-05-12"), {**_fact(), "route": "list"}])
    assert rows[0]["verdict"] == "exact"
    assert rows[0]["routes"] == {"list": "missing", "summary": "exact"}


def test_a_date_belonging_to_another_named_gold_item_is_not_invented():
    oslo = {**UNDATED, "match": "Oslo"}
    move = {**_fact(valid_from="2026-05-12"), "content": "The office moved from Oslo to Riga effective May 12."}
    rows = ed.score_case([oslo, STATE], [move])
    assert [(r["verdict"], r["shared"]) for r in rows] == [("exact", True), ("exact", False)]
    # The move stored as a one-day event on Riga's start day is Riga's date too (live run, p01).
    point_move = {**move, "event_date": "2026-05-12", "valid_from": "2026-05-12", "valid_to": "2026-05-12"}
    assert ed.score_case([oslo, STATE], [point_move])[0]["verdict"] == "exact"
    # A date no gold item owns is still invented.
    wrong = {**move, "valid_from": "2026-04-20"}
    assert ed.score_case([oslo, STATE], [wrong])[0]["verdict"] == "invented"


async def test_dry_run_reaches_the_real_handlers():
    settings = ed.build_settings(None, env_file=None)
    scripted = ed.ScriptedClient()
    cases = json.loads(SAMPLE.read_text(encoding="utf-8"))["cases"]
    results = {r["case_id"]: r for r in await ed.run(cases, settings, ed._CountingClient(scripted))}

    assert all(r["status"] == "ok" for r in results.values())
    # Real prompts: the W blocks with the episode start, and the list prompt's observation date.
    summary_prompts = [t for p, t in scripted.prompts if p == "episode_summarizer"]
    assert len(summary_prompts) == 3
    assert all("EPISODE_START_TIMESTAMP: 2026-04-20T15:00:00+00:00" in t for t in summary_prompts)
    assert all("DATE SPANS AND STATES" in t for t in summary_prompts)
    assert any(p == "enumerative_extractor" and "Observation date: 2026-04-20" in t for p, t in scripted.prompts)

    sources = {f["source"] for r in results.values() for f in r["facts"]}
    assert sources == {"episode_summarizer", "enumerative_extractor", "fact_extractor"}
    assert all(f["mentioned_at"] == "2026-04-20T15:00:00+00:00" for r in results.values() for f in r["facts"])

    assert [g["verdict"] for g in results["s01"]["gold"]] == ["exact"]
    assert results["s01"]["gold"][0]["routes"] == {"summary": "exact"}
    assert results["s02"]["list_admitted"] and not results["s02"]["fallback_ran"]
    assert [(g["verdict"], g["routes"]) for g in results["s02"]["gold"]] == [
        ("exact", {"list": "exact"}), ("exact", {"list": "exact"}),
    ]
    assert results["s03"]["fallback_ran"] and not results["s03"]["list_admitted"]
    assert results["s03"]["gold"][0]["routes"] == {"fallback": "exact"}
    assert results["s01"]["calls"] == {"episode_summarizer": 1}


def test_cli_dry_run_writes_out_and_report(tmp_path):
    out, report = tmp_path / "dates.jsonl", tmp_path / "dates.md"
    code = ed.main(["--dry-run", "--cases", str(SAMPLE), "--limit", "2", "--env-file", str(tmp_path / "none.env"),
                    "--out", str(out), "--report", str(report)])
    assert code == 0
    assert len(out.read_text(encoding="utf-8").splitlines()) == 2
    text = report.read_text(encoding="utf-8")
    assert "DRY RUN" in text and "### By route" in text and "| episode_summarizer | 2 |" in text
