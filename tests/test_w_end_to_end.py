"""Exact-day dates, end to end (Codex deferred-recovery review, 2026-12-14): natural utterances through both
extraction routes, the write, an interrupted sleep and rendered recall.

Each case writes two episodes, each one user utterance: the summary route (the summarizer's candidates, stored by
``FactExtractor`` with a subject and no keys) or the list route (``FactExtractor`` hands an enumerable transcript to
``EnumerativeExtractor``, which stores conflict-slot keys; the keyed write path and the keyed sweep run). The second
episode is written with the hourly classifier budget spent, so a pair only the keyed path judges ("far": the two
texts are linked by their keys alone) is deferred; sleep then runs once with the budget still spent and once after
the hour rolls over. "near" texts are also met by the contradiction scan, which no key budget gates. The current
and as-of reads are rendered as ``recall_deep`` renders them (``_format_pipeline_text`` with dates).

No model is called. Every reply is scripted at the model boundary and keyed on the prompt's text, so a pair or an
utterance that reaches a judge it should not fails loudly: the summarizer, the list extractor, the pair classifier,
the dedup tiebreaker, the date-window parser and the sleep judges (F031 and F027).
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text

import nous.handlers as handlers_module
import nous.handlers.enumerative_extractor as enumerative_module
import nous.handlers.episode_summarizer as summarizer_module
import nous.handlers.sleep_handler as sleep_module
from nous.api.retrieval_pipeline import run_recall_pipeline
from nous.api.tools import _format_pipeline_text
from nous.config import Settings
from nous.handlers.episode_summarizer import EpisodeSummarizer
from nous.handlers.fact_extractor import FactExtractor
from nous.handlers.sleep_handler import SleepHandler
from nous.heart import Heart
from nous.heart.date_window import DateWindow
from nous.heart.schemas import EpisodeInput
from nous.storage.models import Fact
from tests.test_w_arrival_order_replay import _Embedder, _NoModel

# key: (utterance, stored text, dates the extractor reports, start of the episode it was said in)
SAID = {
    "orig": (
        "Big news from work: the office moved to Quito on January 15, after months of planning the relocation.",
        "The office moved to Quito on 2026-01-15.",
        {"valid_from": "2026-01-15"},
        datetime(2026, 1, 16, 9, tzinfo=UTC),
    ),
    "orig_point": (  # the old one-day shape a correction to a state must still reach (Codex #1070)
        "The movers finished at last and the office moved into its Quito site on January 15, a long day for all.",
        "The office moved into its Quito site on 2026-01-15.",
        {"event_date": "2026-01-15"},
        datetime(2026, 1, 16, 9, tzinfo=UTC),
    ),
    "correction": (
        "Correction to what I told you: the office moved to Quito on January 12, not January 15. Sorry about that.",
        "Correction: the office moved to Quito on 2026-01-12, not on 2026-01-15.",
        {"valid_from": "2026-01-12"},
        datetime(2026, 1, 20, 9, tzinfo=UTC),
    ),
    "visit": (
        "The office team visited Lima on February 3 for a client meeting and flew back the same evening.",
        "The office team visited Lima on 2026-02-03.",
        {"event_date": "2026-02-03"},
        datetime(2026, 2, 4, 9, tzinfo=UTC),
    ),
    "ambiguous": (
        "I think the office has been in Quito since mid-January or so, I don't remember the exact day anymore.",
        "The office has been in Quito since mid-January 2026.",
        {},  # no exact day: the exact-day rule stores no date
        datetime(2026, 2, 10, 9, tzinfo=UTC),
    ),
    "negation": (
        "In the end the office did not move to Lima on March 1; that plan was dropped before anything happened.",
        "The office did not move to Lima on 2026-03-01.",
        {"event_date": "2026-03-01"},
        datetime(2026, 3, 2, 9, tzinfo=UTC),
    ),
}
_BY_TEXT = {stored: key for key, (_u, stored, _d, _t) in SAID.items()}
CORRECTION_VERDICT = {
    "relation": "CORRECTION",
    "current_fact": "new",
    "confidence": 0.95,
    "corrected_claim": "2026-01-15",
    "corrected_to": "2026-01-12",
}
# (old, new) -> what a faithful judge says. Anything not listed is a pair no path should judge.
JUDGE = {
    ("orig", "correction"): CORRECTION_VERDICT,
    ("orig_point", "correction"): CORRECTION_VERDICT,
    # backfill: the correction stored first; the original is no correction of it, the two disagree
    ("correction", "orig"): {"relation": "CONTRADICTION", "current_fact": "old", "confidence": 0.9},
    ("orig", "ambiguous"): {"relation": "REFINEMENT", "current_fact": "new", "confidence": 0.8},
    ("orig", "negation"): {"relation": "UNRELATED", "current_fact": "new", "confidence": 0.9},
    ("orig", "visit"): {"relation": "UNRELATED", "current_fact": "new", "confidence": 0.9},
}


def _vectors(cos: float) -> dict[str, list[float]]:
    """Each fact on one axis at its own cosine to the others, near ``cos``: "near" (0.90-0.93) is above the
    subject path's line and inside the contradiction band, below dedup; "far" (0.30-0.33) pairs only by keys."""
    out = {}
    for i, (_key, (_u, stored, _d, _t)) in enumerate(SAID.items(), start=1):
        c = cos + 0.006 * i
        v = [0.0] * 1536
        v[0], v[i] = math.sqrt(c), math.sqrt(1 - c)
        out[stored] = v
    return out


class _Embed(_Embedder):
    async def embed_batch(self, texts: list[str], *, fail_fast: bool = False) -> list[list[float]]:
        return [await self.embed(t) for t in texts]


def _utterance_in(message: str) -> str:
    (key,) = [k for k, (utterance, *_r) in SAID.items() if utterance in message]
    return key


async def _summarizer(_client, **kw) -> str:
    key = _utterance_in(kw["user_message"])
    _u, stored, dates, _t = SAID[key]
    fact = {"subject": "office location", "content": stored, "category": "technical", **dates}
    return json.dumps({"summary": f"The user said: {stored}", "key_points": [], "candidate_facts": [fact]})


async def _list_extractor(**kw) -> dict:
    key = _utterance_in(kw["user_message"])
    _u, stored, dates, _t = SAID[key]
    fact = {"content": stored, "subject_key": "office", "attribute_key": "location", "entities": [], **dates}
    return {"facts": [{**fact, "category": "technical"}]}


def _model(calls: list):
    """The pair classifier and the dedup tiebreaker, as ``nous.handlers.call_background_llm_structured``."""

    async def call(**kw) -> dict:
        message = kw["user_message"]
        found = sorted((message.find(stored), key) for stored, key in _BY_TEXT.items() if stored in message)
        if kw["tool_name"] == "classify_dedup":
            return {"verdict": "DISTINCT"}
        assert kw["tool_name"] == "classify_facts" and len(found) == 2, kw["tool_name"]
        pair = (found[0][1], found[1][1])  # the prompt lists OLD before NEW
        assert pair in JUDGE, f"an unexpected pair was judged: {pair}"
        calls.append(pair)
        return dict(JUDGE[pair])

    return call


async def _sleep_judge(**kw) -> dict:
    """F031 keeps every pair (it never acts on dated pairs it cannot validate); F027 refuses to merge."""
    if kw["tool_name"] == "merge_facts":
        return {"should_merge": False, "refuse_reason": "stub: different claims", "confidence": 0.9}
    return {"action": "KEEP_BOTH", "confidence": 0.9, "reason": "stub", "merged_content": ""}


class _Dates:
    """The date-window parser: the as-of day, or no window for the current read."""

    def __init__(self) -> None:
        self.day: date | None = None

    async def parse(self, _query: str, _today: date) -> DateWindow | None:
        return DateWindow(start=self.day, end=self.day) if self.day else None


async def _episode(heart: Heart, key: str, route: str, settings: Settings, spent: bool) -> None:
    utterance, _stored, _dates, said_at = SAID[key]
    transcript = f"user: {utterance}\nassistant: Noted."
    ep = await heart.start_episode(EpisodeInput(summary=f"episode {key}"))
    async with heart.db.session() as s:
        await s.execute(text("UPDATE heart.episodes SET started_at = :t WHERE id = :i"), {"t": said_at, "i": ep.id})
        await s.commit()
    if spent:  # this hour's classifier calls are used up
        heart.facts._key_bucket, heart.facts._key_calls = int(time.monotonic() // 3600), 10**6
    summary = await EpisodeSummarizer(heart, None, settings, None, llm_client=object()).summarize_episode(
        ep.id, transcript, agent_id=settings.agent_id
    )
    assert summary is not None
    llm = _NoModel() if route == "list" else None  # the list leg needs a client; nothing reaches it
    ids = await FactExtractor(heart, settings, None, llm_client=llm, dedup_via_search=False).extract_and_store(
        summary=summary, episode_id=str(ep.id), transcript=transcript
    )
    assert len(ids) == 1


async def _sleep(heart: Heart, settings: Settings) -> dict:
    brain = MagicMock()
    brain.emit_event = AsyncMock()
    sleep = SleepHandler(brain, heart, settings, MagicMock(), llm_client=_NoModel())
    stats: dict = {}
    assert await sleep._phase_resolve_contradictions(stats)
    assert await sleep._phase_sweep_key_conflicts(stats)
    assert await sleep._phase_cluster_consolidation(stats)
    return stats


async def _render(heart: Heart, settings: Settings, dates: _Dates, day: date | None) -> tuple[str, set[str]]:
    """The read as ``recall_deep`` renders it, with dates, and the keys of the rows it shows. With ``day`` the
    question names that day and the date-window parser returns it; the date leg is fused with the other legs, never
    a filter, so the output is taken as it is."""
    dates.day = day
    brain = MagicMock(db=heart.db, agent_id=settings.agent_id)  # the real contradiction query
    for name in ("neighbors", "query", "_query", "get_contradictions"):
        setattr(brain, name, AsyncMock(return_value=[]))
    query = f"Where was the office on {day:%B} {day.day}, {day.year}?" if day else "Where is the office?"
    results, stats = await run_recall_pipeline(query, heart, brain, settings, limit=10, memory_types=["fact"])
    rendered = _format_pipeline_text(results, stats, ["fact"], temporal_render=True)
    assert "check failed" not in rendered, rendered
    return rendered, {_BY_TEXT[r.description] for r in results}


_TAG = re.compile(r"\[(since )?(\d{4}-\d{2}-\d{2})\]")


def _tag_holds_on(tag: str, day: date) -> bool:
    """What a rendered date tag says about ``day``: "[2026-02-03]" is that day only, "[since 2026-01-12]" from then
    on."""
    since, start = _TAG.fullmatch(tag).groups()
    start = date.fromisoformat(start)
    return start <= day if since else start == day


D = date
# Each stored row's own dates, which no case here changes (nothing is closed).
INTERVALS = {
    "orig": (D(2026, 1, 15), None),
    "orig_point": (D(2026, 1, 15), D(2026, 1, 15)),
    "correction": (D(2026, 1, 12), None),
    "visit": (D(2026, 2, 3), D(2026, 2, 3)),
    "negation": (D(2026, 3, 1), D(2026, 3, 1)),
    "ambiguous": None,
}
TAGS = {
    "orig": "[since 2026-01-15]",
    "orig_point": "[2026-01-15]",
    "correction": "[since 2026-01-12]",
    "visit": "[2026-02-03]",
    "ambiguous": "",
    "negation": "[2026-03-01]",
}
# case: (episodes in ingestion order, as-of days that tell the rows apart)
CASES = {
    "correction": (("orig", "correction"), (D(2026, 1, 11), D(2026, 1, 13), D(2026, 1, 15))),
    "point_correction": (("orig_point", "correction"), (D(2026, 1, 11), D(2026, 1, 13), D(2026, 1, 15))),
    "backfill": (("correction", "orig"), (D(2026, 1, 11), D(2026, 1, 13), D(2026, 1, 15))),
    "point_backfill": (("correction", "orig_point"), (D(2026, 1, 11), D(2026, 1, 13), D(2026, 1, 15))),
    "visit": (("orig", "visit"), (D(2026, 1, 14), D(2026, 2, 3), D(2026, 2, 4))),
    "ambiguous": (("orig", "ambiguous"), (D(2026, 1, 14), D(2026, 1, 20))),
    "negation": (("orig", "negation"), (D(2026, 1, 14), D(2026, 3, 1), D(2026, 3, 2))),
}
COSINES = {"near": 0.9, "far": 0.3}


def _expected(case: str, route: str, cos: str, s: bool) -> tuple[dict, list, bool]:
    """(retired row -> successor, the judgment trail at write / interrupted sleep / restored sleep, flagged).

    Written from the rules before the run. A two-start correction ingested before the claim it corrects
    ("backfill") is judged in statement order, the correction as NEW, when that order is reliable: under S the
    episode times (``mentioned_at``); with S off only ``learned_at``, which puts the original last, so both stay,
    flagged. A summary-route correction the key budget deferred is recorded and judged by the next sleep with
    budget."""
    if case == "correction":  # near: the contradiction scan, which no key budget gates, replaces at write
        trail = [[], [], [("orig", "correction")]] if cos == "far" else [[("orig", "correction")]] * 3
        return {"orig": "correction"}, trail, False
    if case == "point_correction":  # summary: deferred by the budget at write, retried by sleep
        return {"orig_point": "correction"}, [[], [], [("orig_point", "correction")]], False
    if case == "backfill":
        if s:  # statement order puts the correction last: judged as NEW, at write (near) or by the sweep (far)
            judged = [("orig", "correction")]
            return {"orig": "correction"}, ([[], [], judged] if cos == "far" else [judged] * 3), False
        judged = [("correction", "orig")]
        trail = [[], [], judged] if cos == "far" else [judged, judged, judged * (1 + (route == "list"))]
        return {}, trail, True
    if case == "point_backfill":
        if route == "list" and s:  # the sweep orients the pair point first, by statement time
            return {"orig_point": "correction"}, [[], [], [("orig_point", "correction")]], False
        # S off, learned_at puts the point last: no reliable order, left alone. Summary route, S on: open gap, the
        # write paths judge a point/span pair only point first, and the stored span is never reoriented.
        return {}, [[], [], []], False
    if case == "ambiguous":  # a REFINEMENT: both stay; the keyed sweep judges it again each time it runs
        judged = [("orig", "ambiguous")]
        if cos == "far":
            return {}, [[], [], judged], False
        return {}, [judged, judged, judged * (1 + (route == "list"))], False
    return {}, [[], [], []], False  # a visit or a negated move on another day: never judged against the state


def _on(key: str, day: date) -> bool:
    span = INTERVALS[key]
    return span is not None and span[0] <= day and (span[1] is None or day <= span[1])


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize(("route", "cos"), [("summary", "near"), ("list", "near"), ("list", "far")])
@pytest.mark.parametrize("case", list(CASES))
async def test_utterances_to_rendered_recall(db, monkeypatch, case, route, cos, s):
    episodes, days = CASES[case]
    retired, trail, flagged = _expected(case, route, cos, s)
    active = set(episodes) - set(retired)
    settings = Settings().model_copy(
        update={
            "agent_id": f"w-e2e-{uuid4().hex[:12]}",
            "temporal_extraction_enabled": True,
            "temporal_intervals_enabled": True,
            "temporal_exact_day_dates_enabled": True,
            "temporal_render_enabled": True,
            "temporal_supersession_enabled": s,
            "temporal_read_intervals_enabled": True,
            "date_leg_enabled": True,
            "supersession_key_resolution_enabled": True,
            "extraction_enumerative_enabled": route == "list",
            "enumerative_density_threshold": 0.0,
            "admission_control_enabled": False,
            "episode_chunks_enabled": False,
        }
    )
    heart = Heart(db, settings, embedding_provider=_Embed(_vectors(COSINES[cos])), owns_embeddings=False)
    dates = _Dates()
    heart.date_window_parser = dates
    calls: list = []
    monkeypatch.setattr(summarizer_module, "call_background_llm", _summarizer)
    monkeypatch.setattr(enumerative_module, "call_background_llm_structured", _list_extractor)
    monkeypatch.setattr(handlers_module, "call_background_llm_structured", _model(calls))
    monkeypatch.setattr(sleep_module, "call_background_llm_structured", _sleep_judge)
    monkeypatch.setattr(heart.facts, "_llm", _NoModel())
    try:
        await _episode(heart, episodes[0], route, settings, spent=False)
        await _episode(heart, episodes[1], route, settings, spent=True)
        seen = [list(calls)]
        await _sleep(heart, settings)  # interrupted: the budget is still spent
        seen.append(list(calls))
        heart.facts._key_bucket = -1  # the hour rolls over: the budget is back
        await _sleep(heart, settings)
        seen.append(list(calls))
        assert seen == trail
        if retired:  # resolved: a later sleep judges nothing again
            await _sleep(heart, settings)
            assert calls == seen[-1]

        async with heart.db.session() as ses:
            rows = (await ses.execute(select(Fact).where(Fact.agent_id == settings.agent_id))).scalars().all()
        by_key = {_BY_TEXT[r.content]: r for r in rows}
        assert set(by_key) == set(episodes)  # every utterance stored once, nothing merged
        assert all((r.subject_key is not None) is (route == "list") for r in rows)  # the route that stored it
        assert {k for k, r in by_key.items() if r.active} == active
        assert {k: _key_of(by_key, r.superseded_by) for k, r in by_key.items() if not r.active} == retired
        a, b = (by_key[k] for k in episodes)
        assert (a.contradiction_of == b.id or b.contradiction_of == a.id) is flagged
        for key in episodes:  # nothing closed: each row keeps its own dates
            assert (by_key[key].valid_from, by_key[key].valid_to) == (INTERVALS[key] or (None, None))

        current, found = await _render(heart, settings, dates, None)
        assert found == active
        for key in active:
            assert f"{SAID[key][1]} {TAGS[key]}".strip() in current, current
        for day in days:  # every row valid that day is shown; any other row's tag says it was not valid then
            as_of, found = await _render(heart, settings, dates, day)
            assert {k for k in active if _on(k, day)} <= found <= active, (day, as_of)
            for key in found:
                assert f"{SAID[key][1]} {TAGS[key]}".strip() in as_of, as_of
                if INTERVALS[key] is not None:  # the tag as rendered, read against the asked day
                    (tag,) = re.findall(re.escape(SAID[key][1]) + r" (\[[^\]]*\])", as_of)
                    assert _tag_holds_on(tag, day) is _on(key, day), (key, day, as_of)
    finally:
        async with db.session() as ses:
            for table in ("heart.facts", "heart.episodes", "nous_system.events", "brain.graph_edges"):
                await ses.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": settings.agent_id})
            await ses.commit()
        await heart.close()


def _key_of(by_key: dict, fact_id) -> str | None:
    return next((k for k, r in by_key.items() if r.id == fact_id), None)
