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
from types import SimpleNamespace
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
from nous.heart.facts import _RETRACTION, _SENTENCE_END
from nous.heart.schemas import EpisodeInput, FactInput
from nous.storage.models import Event, Fact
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
    # Summary route, live shape (Codex round-2 answers, item 5): each fact under its own subject, and the correction
    # stored as a one-day move whose text drops the "not ..." the user said.
    "home": (
        "Finally settled: I moved to Valencia on April 14, and the flat is still full of boxes.",
        "The user lives in Valencia, having moved there on April 14, 2026.",
        {"valid_from": "2026-04-14", "subject": "User's residence", "category": "person"},
        datetime(2026, 4, 16, 9, tzinfo=UTC),
    ),
    "home_fix": (
        "Small correction about my move: I actually moved to Valencia on April 9, not April 14. "
        "The 14th was when the furniture arrived.",
        "The user moved to Valencia on April 9, 2026.",
        {"event_date": "2026-04-09", "subject": "Move to Valencia", "category": "event"},
        datetime(2026, 4, 20, 9, tzinfo=UTC),
    ),
    "home_visit": (  # same city, a day before the start, nothing retracted: a visit, never judged
        "Before the move I took a day trip and visited Valencia on April 9 to look at a few flats.",
        "The user visited Valencia on April 9, 2026.",
        {"event_date": "2026-04-09", "subject": "Trip to Valencia", "category": "event"},
        datetime(2026, 4, 20, 9, tzinfo=UTC),
    ),
    "home_other": (  # retracts the start's day, but of another claim (another city)
        "Small correction about my trip: I actually flew to Madrid on April 9, not April 14, for the conference.",
        "The user flew to Madrid on April 9, 2026.",
        {"event_date": "2026-04-09", "subject": "Trip to Madrid", "category": "event"},
        datetime(2026, 4, 20, 9, tzinfo=UTC),
    ),
    "home_since": (  # the correction stored as an open state under another subject, the "not ..." only said
        "Quick correction on the move: I actually moved to Valencia on April 9, not April 14; the 14th was only "
        "the furniture.",
        "The user has lived in Valencia since April 9, 2026.",
        {"valid_from": "2026-04-09", "subject": "Move to Valencia", "category": "event"},
        datetime(2026, 4, 20, 9, tzinfo=UTC),
    ),
    "home_trip": (  # retracts the start's day, same city, but a visit: no move, so no evidence of the state
        "Small correction about my trip: I actually visited Valencia on April 9, not April 14, to see the flat.",
        "The user visited Valencia to see the flat on April 9, 2026.",
        {"event_date": "2026-04-09", "subject": "Valencia flat visit", "category": "event"},
        datetime(2026, 4, 20, 9, tzinfo=UTC),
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
    # the state against the correction as the user said it (the stored point dropped the "not April 14")
    ("home", "home_fix:said"): {**CORRECTION_VERDICT, "corrected_claim": "2026-04-14", "corrected_to": "2026-04-09"},
    ("home", "home_since:said"): {**CORRECTION_VERDICT, "corrected_claim": "2026-04-14", "corrected_to": "2026-04-09"},
    # the two stored states alone read as a move (no retraction in either text): judged so, it would close the
    # correction the day before the wrong start
    ("home", "home_since"): {"relation": "UPDATE", "current_fact": "new", "confidence": 0.9},
}
# The user's retracting sentences, as record_start_evidence keeps them.
_BY_UTTERANCE = {
    said: f"{key}:said"
    for key, (utterance, *_r) in SAID.items()
    for said in _SENTENCE_END.split(utterance)
    if _RETRACTION.search(said)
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
        said = {**_BY_TEXT, **_BY_UTTERANCE}  # a stored text, or a user turn the stored text dropped words of
        found = sorted((message.find(t), key) for t, key in said.items() if t in message)
        turn = next((key for _i, key in found if key.endswith(":said")), None)
        if turn:  # a start correction: the judge reads the replacement row beside the user's turn
            row = turn.removesuffix(":said")
            assert row in {key for _i, key in found}, f"the judge did not see the replacement row {row}"
            found = [f for f in found if f[1] != row]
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
    entries = [f"User: {utterance}", "Assistant: Noted."]
    transcript = "\n\n".join(entries)
    ep = await heart.start_episode(EpisodeInput(summary=f"episode {key}"))
    async with heart.db.session() as s:
        # The transcript and the user's retracting sentences are stored before its facts are extracted, as
        # end_session leaves them in prod.
        await s.execute(
            text("UPDATE heart.episodes SET started_at = :t, transcript = :tr WHERE id = :i"),
            {"t": said_at, "tr": transcript, "i": ep.id},
        )
        await heart.facts.record_start_evidence(ep.id, entries, s)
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
        if s:  # statement time puts the stored correction last: judged point first (summary: deferred, then sleep)
            return {"orig_point": "correction"}, [[], [], [("orig_point", "correction")]], False
        # S off, learned_at puts the point last: no reliable order. The subject path (summary) sees the stored span
        # retract the point's day and flags both unjudged; the keyed sweep (list) leaves them alone.
        return {}, [[], [], []], route == "summary"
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


HOME_DAYS = (D(2026, 4, 8), D(2026, 4, 9), D(2026, 4, 12), D(2026, 4, 14))  # before, on, between, on the wrong start
HOME_INTERVALS = {
    "home": (D(2026, 4, 14), None),
    "home_fix": (D(2026, 4, 9), D(2026, 4, 9)),
    "home_visit": (D(2026, 4, 9), D(2026, 4, 9)),
    "home_other": (D(2026, 4, 9), D(2026, 4, 9)),
    "home_trip": (D(2026, 4, 9), D(2026, 4, 9)),
    "home_since": (D(2026, 4, 9), None),
}


@pytest.mark.postgres_only
@pytest.mark.parametrize("spent", [False, True], ids=["budget", "spent"])
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("order", ["forward", "backfill"])
@pytest.mark.parametrize("other", ["home_fix", "home_since", "home_visit", "home_other", "home_trip"])
async def test_summary_point_corrects_a_state_start(db, monkeypatch, other, order, s, spent):
    """The summary route's corrected start (Codex round-2 answers, item 5): the state "lives in Valencia since April
    14" and the correction stored as a one-day move on April 9, each under its own subject, the stored point without
    the "not April 14" the user said. Judged only because the user's turn retracts the state's start; recovered in
    either ingestion order when statement order is reliable (forward; backfill under S), the point becoming the state
    from April 9 and the wrong state retired into it. S off backfill: both stay, flagged, unjudged. A visit, a
    retraction about another city, or a retracted visit (no move: no evidence of the state) is never judged."""
    episodes = ("home", other) if order == "forward" else (other, "home")
    corrects = other in ("home_fix", "home_since")
    recovers = corrects and (order == "forward" or s)
    pair = [("home", f"{other}:said")] if recovers else []
    trail = [[], [], pair] if spent else [pair] * 3
    flagged = corrects and not recovers
    intervals = dict(HOME_INTERVALS)
    if recovers:
        intervals[other] = (D(2026, 4, 9), None)
    tags = {k: f"[since {v[0]}]" if v[1] is None else f"[{v[0]}]" for k, v in intervals.items()}
    active = set(episodes) - ({"home"} if recovers else set())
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
            "extraction_enumerative_enabled": False,
            "admission_control_enabled": False,
            "episode_chunks_enabled": False,
        }
    )
    heart = Heart(db, settings, embedding_provider=_Embed(_vectors(0.84)), owns_embeddings=False)
    dates = _Dates()
    heart.date_window_parser = dates
    calls: list = []
    monkeypatch.setattr(summarizer_module, "call_background_llm", _summarizer)
    monkeypatch.setattr(handlers_module, "call_background_llm_structured", _model(calls))
    monkeypatch.setattr(sleep_module, "call_background_llm_structured", _sleep_judge)
    monkeypatch.setattr(heart.facts, "_llm", _NoModel())
    try:
        await _episode(heart, episodes[0], "summary", settings, spent=False)
        await _episode(heart, episodes[1], "summary", settings, spent=spent)
        seen = [list(calls)]
        await _sleep(heart, settings)  # interrupted: the budget is still spent
        seen.append(list(calls))
        heart.facts._key_bucket = -1  # the hour rolls over: the budget is back
        await _sleep(heart, settings)
        seen.append(list(calls))
        assert seen == trail
        await _sleep(heart, settings)  # settled: a later sleep judges nothing again
        assert calls == seen[-1]

        async with heart.db.session() as ses:
            rows = (await ses.execute(select(Fact).where(Fact.agent_id == settings.agent_id))).scalars().all()
        by_key = {_BY_TEXT[r.content]: r for r in rows}
        assert set(by_key) == set(episodes)  # every utterance stored once, nothing merged
        assert {k for k, r in by_key.items() if r.active} == active
        retired = {k: _key_of(by_key, r.superseded_by) for k, r in by_key.items() if not r.active}
        assert retired == ({"home": other} if recovers else {})
        a, b = (by_key[k] for k in episodes)
        assert (a.contradiction_of == b.id or b.contradiction_of == a.id) is flagged
        for key in episodes:
            assert (by_key[key].valid_from, by_key[key].valid_to) == intervals[key]
        if recovers:  # the corrected state keeps the residence's subject and class (a profile fact)
            fixed = by_key[other]
            assert (fixed.subject, fixed.category, fixed.event_date) == ("User's residence", "person", None)

        def on(key: str, day: date) -> bool:
            start, end = intervals[key]
            return start <= day and (end is None or day <= end)

        current, found = await _render(heart, settings, dates, None)
        assert found == active
        for key in active:
            assert f"{SAID[key][1]} {tags[key]}" in current, current
        for day in HOME_DAYS:  # every row valid that day is shown; any other row's tag says it was not valid then
            as_of, found = await _render(heart, settings, dates, day)
            assert {k for k in active if on(k, day)} <= found <= active, (day, as_of)
            for key in found:
                (tag,) = re.findall(re.escape(SAID[key][1]) + r" (\[[^\]]*\])", as_of)
                assert tag == tags[key] and _tag_holds_on(tag, day) is on(key, day), (key, day, as_of)
            if recovers:  # the answer: in Valencia from April 9 on, not before
                shown = [k for k in found if on(k, day)]
                assert shown == ([other] if day >= D(2026, 4, 9) else []), (day, as_of)
    finally:
        async with db.session() as ses:
            for table in ("heart.facts", "heart.episodes", "nous_system.events", "brain.graph_edges"):
                await ses.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": settings.agent_id})
            await ses.commit()
        await heart.close()


def _key_of(by_key: dict, fact_id) -> str | None:
    return next((k for k, r in by_key.items() if r.id == fact_id), None)


# ---------------------------------------------------------------------------
# Start corrections, written directly (no extraction): the lookup's abstentions and the judge's dates
# ---------------------------------------------------------------------------

HOME = "The user lives in Valencia, having moved there on April 14, 2026."
FIX_SAID = "Small correction about my move: I actually moved to Valencia on April 9, not April 14."
START_VERDICT = {**CORRECTION_VERDICT, "corrected_claim": "2026-04-14", "corrected_to": "2026-04-09"}


async def _start_heart(
    db, monkeypatch, *, s: bool = False, switch: bool = True, verdict: dict | None = START_VERDICT, **extra
):
    settings = Settings().model_copy(
        update={
            **extra,
            "agent_id": f"w-start-{uuid4().hex[:12]}",
            "temporal_extraction_enabled": True,
            "temporal_intervals_enabled": True,
            "temporal_exact_day_dates_enabled": switch,
            "temporal_supersession_enabled": s,
            "supersession_key_resolution_enabled": True,
            "admission_control_enabled": False,
        }
    )
    heart = Heart(db, settings, embedding_provider=_Embed({}), owns_embeddings=False)
    monkeypatch.setattr(heart.facts, "_llm", _NoModel())
    cls = AsyncMock(return_value=verdict)
    monkeypatch.setattr(heart.facts, "_classify_fact_pair", cls)
    return heart, cls


_AXIS = iter(range(10, 10**6))


async def _told(
    heart: Heart, user: str, *facts: dict, assistant: str = "Noted.", at: datetime | None = None, vectors=None
) -> list:
    """One exchange (its transcript and the user's retracting sentences, as end_session leaves them in prod) and the
    facts stored from it, each on its own axis unless ``vectors`` are given: no other path pairs them."""
    ep = await heart.start_episode(EpisodeInput(summary="told"))
    async with heart.db.session() as s:
        entries = [f"User: {user}", f"Assistant: {assistant}"]
        await s.execute(
            text("UPDATE heart.episodes SET transcript = :tr WHERE id = :i"),
            {"tr": "\n\n".join(entries), "i": ep.id},
        )
        await heart.facts.record_start_evidence(ep.id, entries, s)
        await s.commit()
    ids = []
    for n, fact in enumerate(facts):
        v = [0.0] * 1536
        v[next(_AXIS) % 1536] = 1.0
        v = vectors[n] if vectors else v
        mentioned = {"mentioned_at": at} if at else {}
        detail = await heart.learn(
            FactInput(source="episode_summarizer", source_episode_id=ep.id, **mentioned, **fact),
            precomputed_embedding=v,
        )
        ids.append(detail.id)
    return ids


def _home(**kw) -> dict:
    return {"content": HOME, "subject": "User's residence", "category": "person", "valid_from": "2026-04-14", **kw}


def _fix(content: str = "The user moved to Valencia on April 9, 2026.", **kw) -> dict:
    return {
        "content": content,
        "subject": "Move to Valencia",
        "category": "event",
        **(kw or {"event_date": "2026-04-09"}),
    }


async def _rows(heart: Heart) -> dict:
    async with heart.db.session() as s:
        rows = (await s.execute(select(Fact).where(Fact.agent_id == heart.facts.agent_id))).scalars().all()
    return {r.id: r for r in rows}


async def _clear(heart: Heart, db) -> None:
    async with db.session() as ses:
        for table in ("heart.facts", "heart.episodes", "nous_system.events", "brain.graph_edges"):
            await ses.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": heart.facts.agent_id})
        await ses.commit()
    await heart.close()


@pytest.mark.postgres_only
@pytest.mark.parametrize("states", [1, 2])
async def test_a_start_correction_is_judged_only_beside_one_open_state_on_the_retracted_day(db, monkeypatch, states):
    """Two open states starting on the retracted day (another claim too): the lookup abstains, nothing is judged."""
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        if states == 2:
            job = {"content": "The user has worked at Lumen since April 14, 2026.", "subject": "User's job"}
            await _told(heart, "I started at Lumen on April 14.", {**job, "valid_from": "2026-04-14"})
        (fix,) = await _told(heart, FIX_SAID, _fix())
        rows = await _rows(heart)
        assert cls.await_count == (1 if states == 1 else 0)
        assert rows[home].superseded_by == (fix if states == 1 else None)
        assert all(r.contradiction_of is None for r in rows.values())
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
async def test_a_retraction_only_the_assistant_said_is_never_judged(db, monkeypatch):
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        echo = "Got it: you moved to Valencia on April 9, not April 14."
        await _told(heart, "To be precise, I moved to Valencia on April 9.", _fix(), assistant=echo)
        rows = await _rows(heart)
        assert cls.await_count == 0 and rows[home].active
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("claim", "to", "said", "replaced"),
    [
        ("2026-04-14", "2026-04-09", FIX_SAID, True),
        ("2026-04-14", "2025-04-09", FIX_SAID, True),
        ("2026-04-14", "2025-04-09", FIX_SAID.replace("April 9,", "April 9, 2026,"), False),
        ("2026-04-15", "2026-04-09", FIX_SAID, False),
    ],
    ids=["stored_days", "year_unsaid", "year_said", "another_start"],
)
async def test_the_corrected_start_is_the_stored_day_never_the_judges(db, monkeypatch, claim, to, said, replaced):
    """A judge's date that is not the rows' own abstains (nothing replaced, nothing flagged), except for a year the
    user never said: then the stored row's year stands. The corrected state starts on the corrector's stored day."""
    verdict = {**START_VERDICT, "corrected_claim": claim, "corrected_to": to}
    heart, cls = await _start_heart(db, monkeypatch, verdict=verdict)
    try:
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        (fix,) = await _told(heart, said, _fix())
        rows = await _rows(heart)
        assert cls.await_count == 1
        assert rows[home].superseded_by == (fix if replaced else None)
        assert all(r.contradiction_of is None for r in rows.values())
        assert (rows[fix].valid_from, rows[fix].valid_to) == (D(2026, 4, 9), None if replaced else D(2026, 4, 9))
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
@pytest.mark.parametrize("order", ["forward", "backfill"])
async def test_an_open_state_on_the_replacement_day_corrects_the_start_too(db, monkeypatch, order):
    """The corrector may be stored as an open state ("since April 9") under another subject: the same gate, and it
    ends as the one corrected state. Under S statement time orders a backfill."""
    heart, cls = await _start_heart(db, monkeypatch, s=True)
    since = _fix("The user has lived in Valencia since April 9, 2026.", valid_from="2026-04-09")
    first, second = (
        ("I moved to Valencia on April 14.", _home(), datetime(2026, 4, 16, tzinfo=UTC)),
        (FIX_SAID, since, datetime(2026, 4, 20, tzinfo=UTC)),
    )
    try:
        told = [first, second] if order == "forward" else [second, first]
        ids = {}
        for user, fact, at in told:
            (ids[fact["content"]],) = await _told(heart, user, fact, at=at)
        rows = await _rows(heart)
        home, fix = rows[ids[HOME]], rows[ids[since["content"]]]
        assert cls.await_count == 1
        assert home.superseded_by == fix.id and fix.active
        assert (fix.valid_from, fix.valid_to, fix.subject, fix.category) == (
            D(2026, 4, 9),
            None,
            "User's residence",
            "person",
        )
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
@pytest.mark.parametrize("spent", [False, True], ids=["budget", "spent"])
async def test_a_correction_stored_by_both_routes_retires_the_state_once_or_abstains(db, monkeypatch, spent):
    """Cross-route: one correcting turn stored as a keyed list state and as a summary point, both on the corrected
    day. Judged at write, the first one stored is the one corrected state and the second finds nothing left to
    correct; deferred, both exist when the retry looks again: two targets, nothing judged."""
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        if spent:
            monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: False)
        keyed = _fix("The user moved to Valencia on April 9, 2026, not April 14.", valid_from="2026-04-09")
        listed, summary = await _told(
            heart, FIX_SAID, {**keyed, "subject_key": "user", "attribute_key": "residence"}, _fix()
        )
        monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: True)
        await heart.facts.retry_deferred_corrections()
        rows = await _rows(heart)
        retired = [r for r in rows.values() if not r.active]
        assert cls.await_count == (0 if spent else 1)
        assert [r.id for r in retired] == ([] if spent else [home])
        assert rows[home].superseded_by == (None if spent else listed)
        assert rows[summary].active and rows[listed].active
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
async def test_with_the_switch_off_no_start_correction_is_looked_up(db, monkeypatch):
    heart, cls = await _start_heart(db, monkeypatch, switch=False)
    monkeypatch.setattr(heart.facts, "_user_turns", AsyncMock(side_effect=AssertionError("looked up")))
    try:
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        await _told(heart, FIX_SAID, _fix())
        rows = await _rows(heart)
        assert cls.await_count == 0 and rows[home].active
    finally:
        await _clear(heart, db)


# Codex round-3 answers, items 2 and 4: each a scripted CORRECTION that must not retire the state.


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("home", "user", "row"),
    [
        (
            HOME,
            "Small correction about my move: I actually moved to Valencia on April 9, not April 14, and Sam moved "
            "there with me.",
            "Sam moved to Valencia on April 9, 2026.",
        ),
        (
            "The user lives in Valencia with Alex, having moved there on April 14, 2026.",
            "Correction: I actually moved to Valencia on April 9, not April 14; Alex moved to Madrid on April 9.",
            "Alex moved to Madrid on April 9, 2026.",
        ),
        (
            HOME,
            "Small correction about my move: I actually moved to Valencia on April 9, not April 14, and so did my "
            "sister.",
            "The user's sister moved to Valencia on April 9, 2026.",
        ),
        (
            HOME,
            "Small correction: I actually moved to Madrid on April 9, not April 14.",
            _fix()["content"].replace("Valencia", "Madrid"),
        ),
        (HOME, FIX_SAID, "The user arrived in Valencia on April 9, 2026."),
        (HOME, FIX_SAID, "The user visited and moved to Valencia on April 9, 2026."),
        (HOME, "Small correction: I actually got to Valencia on April 9, not April 14.", _fix()["content"]),
        (HOME, "Small correction: I moved to Valencia, not on April 14. It was April 9.", _fix()["content"]),
        (
            "The user moved house on April 14, 2026.",
            "Small correction: I actually moved house on April 9, not April 14.",
            "The user moved house on April 9, 2026.",
        ),
        (  # independent review (b): the leading "User" of both rows is no shared place
            "User lives in Valencia, having moved there on April 14, 2026.",
            "Small correction: I moved to Valencia on April 9, not April 14, and I started at Acme that same day.",
            {"content": "User works at Acme since April 9, 2026.", "valid_from": "2026-04-09"},
        ),
        # Codex round-4 answers, item 2: claim identity
        (
            HOME,
            "Small correction: I actually moved from Valencia on April 9, not April 14.",
            "The user moved from Valencia on April 9, 2026.",
        ),
        (
            HOME,
            "Small correction: I actually moved my office to Valencia on April 9, not April 14.",
            "The user moved their office to Valencia on April 9, 2026.",
        ),
        (HOME, "Small correction: I think my sister moved to Valencia on April 9, not April 14.", _fix()["content"]),
        (HOME, "Small correction: she said I moved to Valencia on April 9, not April 14.", _fix()["content"]),
        ("The user has worked in Valencia since April 14, 2026.", FIX_SAID, _fix()["content"]),
        (
            "The user lives in Valencia, having moved there from Madrid on April 14, 2026.",
            "Small correction: I actually moved to Valencia from Madrid on April 9, not April 14.",
            "The user moved to Madrid from Valencia on April 9, 2026.",
        ),
        (HOME, FIX_SAID, "The user lives in Valencia as of April 9, 2026."),
        (HOME, "Small correction: I nearly moved to Valencia on April 9, not April 14.", _fix()["content"]),
        ("The user previously lived in Valencia since April 14, 2026.", FIX_SAID, _fix()["content"]),
        (HOME, "Small correction: I think I moved to Valencia on April 9, not April 14.", _fix()["content"]),
        (
            HOME,
            "Small correction: I moved on from Valencia on April 9, not April 14.",
            "The user moved on from Valencia on April 9, 2026.",
        ),
        (HOME, "Small correction: I wish I had moved to Valencia on April 9, not April 14.", _fix()["content"]),
        (HOME, "Small correction: I doubt I moved to Valencia on April 9, not April 14.", _fix()["content"]),
        (HOME, "Small correction: I'm not sure I moved to Valencia on April 9, not April 14.", _fix()["content"]),
    ],
    ids=[
        "sam_same_city",
        "alex_shared_name",
        "sisters_move",
        "another_city",
        "row_says_no_move",
        "row_says_a_visit",
        "turn_says_no_move",
        "day_in_another_clause",
        "no_place",
        "another_claim_same_day",
        "moved_from",
        "moved_my_office",
        "my_sister_i_think",
        "she_said",
        "an_employment_state",
        "direction_swapped",
        "point_says_no_move",
        "nearly_moved",
        "previously_lived",
        "i_think_i_moved",
        "moved_on_from",
        "i_wish_i_had",
        "i_doubt",
        "not_sure",
    ],
)
async def test_another_actors_move_never_corrects_the_users_start(db, monkeypatch, home, user, row):
    """The retracting clause and the row promoted must be the user's own move to the state's place."""
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (state,) = await _told(heart, "I moved to Valencia on April 14.", _home(content=home))
        await _told(heart, user, _fix(**row) if isinstance(row, dict) else _fix(row))
        rows = await _rows(heart)
        assert cls.await_count == 0 and rows[state].active and rows[state].superseded_by is None
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    "row", ["The user visited Valencia on April 9, 2026.", "The user moved to Valencia on April 9, 2026."]
)
async def test_a_clause_with_a_move_and_a_visit_corrects_nothing(db, monkeypatch, row):
    """The state says no move verb ("is based in"); the correcting clause says both a visit and a move."""
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        based = _home(content="The user is based in Valencia since April 14, 2026.")
        (state,) = await _told(heart, "I have been based in Valencia since April 14.", based)
        mixed = "Correction: I visited Valencia on April 9, not April 14, then moved there."
        (fix,) = await _told(heart, mixed, _fix(row))
        rows = await _rows(heart)
        assert cls.await_count == 0 and rows[state].active
        assert rows[fix].valid_to == D(2026, 4, 9)  # never widened into a continuing state
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
async def test_an_assistant_line_beginning_user_is_not_the_users_turn(db, monkeypatch):
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (state,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        example = "You could put it like this:\nUser: I actually moved to Valencia on April 9, not April 14."
        await _told(heart, "How do I tell my landlord the date?", _fix(), assistant=example)
        rows = await _rows(heart)
        assert cls.await_count == 0 and rows[state].active
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
@pytest.mark.parametrize("order", ["forward", "backfill"])
@pytest.mark.parametrize("spent", [False, True], ids=["budget", "spent"])
async def test_a_same_slot_open_correction_is_the_gates_before_the_key_path(db, monkeypatch, order, spent):
    """S on, one full slot, the stored correction ("since April 9") without the "not April 14": judged on the stored
    texts the key path reads a move and closes it on April 13. The gate reserves the pair first; with the budget
    spent at write, the sleep's retry judges it before the key sweep."""
    heart, cls = await _start_heart(db, monkeypatch, s=True)
    monkeypatch.setattr(sleep_module, "call_background_llm_structured", _sleep_judge)

    async def judge(old: str, new: str) -> dict:
        return (
            dict(START_VERDICT) if FIX_SAID in new else {"relation": "UPDATE", "current_fact": "new", "confidence": 0.9}
        )

    cls.side_effect = judge
    slot = {"subject_key": "user", "attribute_key": "residence"}
    since = _fix("The user has lived in Valencia since April 9, 2026.", valid_from="2026-04-09", **slot)
    told = [
        ("I moved to Valencia on April 14.", _home(**slot), datetime(2026, 4, 16, tzinfo=UTC)),
        (FIX_SAID, since, datetime(2026, 4, 20, tzinfo=UTC)),
    ]
    try:
        ids = []
        for user, fact, at in told if order == "forward" else told[::-1]:
            ids += await _told(heart, user, fact, at=at)
            monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: not spent)
        if spent:
            monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: True)
            await _sleep(heart, heart.facts._settings)
        rows = await _rows(heart)
        home, fix = (rows[i] for i in (ids if order == "forward" else ids[::-1]))
        assert home.superseded_by == fix.id and not home.active
        assert (fix.active, fix.valid_from, fix.valid_to) == (True, D(2026, 4, 9), None)
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["turn_edited", "turn_reworded", "second_row"])
async def test_a_deferred_start_correction_rechecks_its_evidence_under_the_lock(db, monkeypatch, change):
    """While the retry's judgment runs, the user's turn changes or a second row on the corrected day appears: the
    lookup run again under the lock no longer finds the same pair on the same turn, and nothing is retired."""
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (state,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: False)
        (fix,) = await _told(heart, FIX_SAID, _fix())
        monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: True)

        async def judge(old: str, new: str) -> dict:
            if change != "second_row":  # the transcript edited under its evidence, or the session ended again
                entries = [f"User: Again: {FIX_SAID}", "Assistant: Noted."]
                async with db.session() as s:
                    ep = await s.scalar(select(Fact.source_episode_id).where(Fact.id == fix))
                    edited = "\n\n".join(entries) if change == "turn_reworded" else "User: I moved on April 9."
                    await s.execute(
                        text("UPDATE heart.episodes SET transcript = :tr WHERE id = :i"), {"tr": edited, "i": ep}
                    )
                    if change == "turn_reworded":  # another sentence that still retracts: the evidence changed
                        await heart.facts.record_start_evidence(ep, entries, s)
                    await s.commit()
            else:
                monkeypatch.setattr(heart.facts, "_key_budget_ok", lambda: False)
                await _told(heart, FIX_SAID, _fix("The user moved to Valencia on April 9, 2026, with the movers."))
            return dict(START_VERDICT)

        cls.side_effect = judge
        await heart.facts.retry_deferred_corrections()
        rows = await _rows(heart)
        assert cls.await_count == 1
        assert rows[state].active and rows[state].superseded_by is None
        assert rows[fix].valid_to == D(2026, 4, 9)
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
async def test_start_evidence_is_a_checked_place_in_the_transcript_never_its_text(db, monkeypatch):
    """Codex round-4 answers, item 3: only a user's sentence that may correct a move is kept, as its span in the
    episode's transcript and a digest; a second end appends (events are never deleted) and the read keeps each
    sentence once; an edited transcript voids it."""
    heart, _cls = await _start_heart(db, monkeypatch)
    entries = [
        f"User: {FIX_SAID} The 14th was when the furniture arrived. My appointment is not April 14.",
        f"Assistant: You could say:\nUser: {FIX_SAID}",
        "User: Thanks, not much else on April 2.",
    ]
    try:
        ep = await heart.start_episode(EpisodeInput(summary="told"))
        async with db.session() as s:
            await s.execute(
                text("UPDATE heart.episodes SET transcript = :tr WHERE id = :i"),
                {"tr": "\n\n".join(entries), "i": ep.id},
            )
            await s.commit()
        for _again in range(2):  # a replayed end appends its own events: the read keeps the sentence once
            await heart.facts.record_start_evidence(ep.id, entries)
        async with db.session() as s:
            found = await s.execute(
                select(Event.data).where(Event.agent_id == heart.facts.agent_id, Event.event_type == "start_evidence")
            )
            kept = list(found.scalars())
            fix = SimpleNamespace(source_episode_id=ep.id)
            assert await heart.facts._user_turns(fix, s) == [FIX_SAID]
            await s.execute(
                text("UPDATE heart.episodes SET transcript = replace(transcript, 'April 9', 'April 8') WHERE id = :i"),
                {"i": ep.id},
            )
            assert await heart.facts._user_turns(fix, s) is None
        assert [(d["turn"], d["part"]) for d in kept] == [(0, 0), (0, 0)]
        assert not any(FIX_SAID in str(v) or "Valencia" in str(v) for d in kept for v in d.values())
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
async def test_rows_that_open_with_user_still_correct_the_start(db, monkeypatch):
    """The actor word is checked as the actor, never counted as a place: "User lives in ..." and "User moved to ..."
    are the user's own move."""
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        bare = "User lives in Valencia, having moved there on April 14, 2026."
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home(content=bare))
        (fix,) = await _told(heart, FIX_SAID, _fix("User moved to Valencia on April 9, 2026."))
        rows = await _rows(heart)
        assert cls.await_count == 1 and rows[home].superseded_by == fix
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
async def test_a_failing_start_correction_keeps_the_fact(db, monkeypatch):
    """Independent review item 6: an error inside the gate undoes only the gate's own writes."""
    heart, cls = await _start_heart(db, monkeypatch)

    async def boom(new, session):
        await session.execute(text("SELECT 1 / 0"))

    try:
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        monkeypatch.setattr(heart.facts, "_start_pair", boom)
        (fix,) = await _told(heart, FIX_SAID, _fix())
        rows = await _rows(heart)
        assert cls.await_count == 0 and rows[home].active and rows[fix].active
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["original_edited", "twin_committed"])
async def test_a_start_correction_at_write_rechecks_its_rows_after_the_judgment(db, monkeypatch, change):
    """Codex round-4 answers, item 2: while the judge ran at the initial write, a second connection edited the
    original to Quito or committed a second April 9 row, and the correction still retired the original. The rows
    are now locked and read fresh after the judgment and the lookup runs again: nothing is retired."""
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home())

        async def judge(old: str, new: str) -> dict:
            async with db.session() as s:  # a second connection, committed while the judgment runs
                if change == "original_edited":
                    row = await s.get(Fact, home)
                    row.content = HOME.replace("Valencia", "Quito")
                else:
                    twin = _fix("The user moved to Valencia on April 9, 2026, with the movers.")
                    s.add(
                        Fact(
                            agent_id=heart.facts.agent_id,
                            content=twin["content"],
                            subject=twin["subject"],
                            category=twin["category"],
                            valid_from=D(2026, 4, 9),
                            valid_to=D(2026, 4, 9),
                            event_date=D(2026, 4, 9),
                            active=True,
                        )
                    )
                await s.commit()
            return dict(START_VERDICT)

        cls.side_effect = judge
        (fix,) = await _told(heart, FIX_SAID, _fix())
        rows = await _rows(heart)
        assert cls.await_count == 1
        assert rows[home].active and rows[home].superseded_by is None
        assert (rows[fix].active, rows[fix].valid_to) == (True, D(2026, 4, 9))
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
async def test_two_writers_of_one_start_correction_never_both_apply(db, monkeypatch):
    """Two correctors on April 9 written at once, each judged slowly: one corrects the start, the other waits for
    its day and then finds nothing left to correct."""
    import asyncio

    heart, cls = await _start_heart(db, monkeypatch)

    async def judge(old: str, new: str) -> dict:
        await asyncio.sleep(0.3)  # both writers are past their lookups at base
        return dict(START_VERDICT)

    try:
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        cls.side_effect = judge
        told = await asyncio.wait_for(
            asyncio.gather(
                _told(heart, FIX_SAID, _fix()),
                _told(heart, FIX_SAID, _fix("The user moved to Valencia on April 9, 2026, with the movers.")),
            ),
            60,
        )
        rows = await _rows(heart)
        fixes = [rows[i] for (i,) in told]
        assert cls.await_count == 1
        assert rows[home].superseded_by in {f.id for f in fixes}
        assert sorted(f.valid_to is None for f in fixes) == [False, True]  # one corrected state, one point kept
    finally:
        await _clear(heart, db)


FIX_10_SAID = "Small correction about my move: I actually moved to Valencia on April 10, not April 14."


async def _per_day_judge(old: str, new: str) -> dict:
    """START_VERDICT for the April 9 corrector, its April 10 counterpart for the other, after a pause in which the
    other writer reaches its own judgment."""
    import asyncio

    await asyncio.sleep(0.3)
    return {**START_VERDICT, "corrected_to": "2026-04-10"} if "April 10" in new else dict(START_VERDICT)


@pytest.mark.postgres_only
async def test_two_writers_correcting_one_start_to_different_days_never_both_apply(db, monkeypatch):
    """Correctors on April 9 and April 10 written at once: no day of theirs is shared, both are judged, and both
    reach their final check; the state's day lock lets one correct the start, the other keeps its point."""
    import asyncio

    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        cls.side_effect = _per_day_judge
        told = await asyncio.wait_for(
            asyncio.gather(
                _told(heart, FIX_SAID, _fix()),
                _told(
                    heart, FIX_10_SAID, _fix("The user moved to Valencia on April 10, 2026.", event_date="2026-04-10")
                ),
            ),
            60,
        )
        rows = await _rows(heart)
        fixes = [rows[i] for (i,) in told]
        assert cls.await_count == 2
        opened = [f.id for f in fixes if f.valid_to is None]
        assert len(opened) == 1 and rows[home].superseded_by == opened[0]
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
async def test_a_held_day_defers_the_write_and_holds_the_retry(db, monkeypatch):
    """Another transaction holds the state's day: the initial write never waits for it (it may hold its own day out
    of order) and defers; the retry waits for the day, then corrects the start."""
    import asyncio

    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (home,) = await _told(heart, "I moved to Valencia on April 14.", _home())
        async with db.session() as holder:
            key = f"fact-day:{heart.facts.agent_id}:2026-04-14"
            await holder.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": key})
            (fix,) = await _told(heart, FIX_SAID, _fix())
            rows = await _rows(heart)
            assert cls.await_count == 1 and rows[home].active and rows[fix].valid_to == D(2026, 4, 9)
            retry = asyncio.create_task(heart.facts.retry_deferred_corrections())
            await asyncio.sleep(0.5)
            assert not retry.done()  # judged, waiting for the day
            await holder.rollback()
        assert await asyncio.wait_for(retry, 30) == 1
        assert cls.await_count == 2
        assert (await _rows(heart))[home].superseded_by == fix
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
async def test_a_start_correction_at_write_survives_statement_times_at_an_offset(db, monkeypatch):
    """The key is taken before the judgment and checked on the rows read back from the database, which returns
    times in UTC: an offset statement time is the same time."""
    from datetime import timedelta, timezone

    at = timezone(timedelta(hours=-5))
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (home,) = await _told(
            heart, "I moved to Valencia on April 14.", _home(), at=datetime(2026, 4, 16, 9, tzinfo=at)
        )
        (fix,) = await _told(heart, FIX_SAID, _fix(), at=datetime(2026, 4, 20, 9, tzinfo=at))
        assert cls.await_count == 1 and (await _rows(heart))[home].superseded_by == fix
    finally:
        await _clear(heart, db)


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("home", "user", "row"),
    [
        (
            HOME,
            "Small correction: I actually relocated to Valencia on April 9, not April 14.",
            "The user relocated to Valencia on April 9, 2026.",
        ),
        (
            "The user has been living in Valencia since April 14, 2026.",
            "Correction: I've been living in Valencia since April 9, not since April 14 as I said before.",
            {"content": "The user has been living in Valencia since April 9, 2026.", "valid_from": "2026-04-09"},
        ),
        (HOME, "Small correction about my move: I moved on April 9, not April 14.", "The user moved on April 9, 2026."),
        (HOME, "Sorry, I misspoke: I actually moved to Valencia on April 9, not April 14.", _fix()["content"]),
    ],
    ids=["relocated_to", "been_living_as_i_said", "placeless_yearless", "second_i_of_the_clause"],
)
async def test_the_users_own_home_still_corrects_the_start(db, monkeypatch, home, user, row):
    """Positive controls for claim identity: "relocated to", "I've been living in", and the user's own "as I said"."""
    heart, cls = await _start_heart(db, monkeypatch)
    try:
        (state,) = await _told(heart, "I moved to Valencia on April 14.", _home(content=home))
        (fix,) = await _told(heart, user, _fix(**row) if isinstance(row, dict) else _fix(row))
        rows = await _rows(heart)
        assert cls.await_count == 1 and rows[state].superseded_by == fix
    finally:
        await _clear(heart, db)
