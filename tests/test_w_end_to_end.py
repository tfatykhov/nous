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


async def _render(heart: Heart, settings: Settings, dates: _Dates, day: date | None) -> str:
    dates.day = day
    brain = MagicMock(db=heart.db, agent_id=settings.agent_id)  # the real contradiction query
    for name in ("neighbors", "query", "_query", "get_contradictions"):
        setattr(brain, name, AsyncMock(return_value=[]))
    results, stats = await run_recall_pipeline(
        "Where is the office?", heart, brain, settings, limit=10, memory_types=["fact"]
    )
    return _format_pipeline_text(results, stats, ["fact"], temporal_render=True)


CASES = {
    # case: (episodes in ingestion order, rows active afterwards, retired row -> its successor)
    "correction": (("orig", "correction"), {"correction"}, {"orig": "correction"}),
    "visit": (("orig", "visit"), {"orig", "visit"}, {}),
    "ambiguous": (("orig", "ambiguous"), {"orig", "ambiguous"}, {}),
    "negation": (("orig", "negation"), {"orig", "negation"}, {}),
    "backfill": (("correction", "orig"), {"correction"}, {"orig": "correction"}),
}
# Gap (reported, not fixed here): a correction stored before the claim it corrects is judged with that claim as
# NEW, and the CORRECTION label only reads "NEW corrects OLD", so both stay (flagged) on every route.
_BACKFILL_GAP = pytest.mark.xfail(strict=True, reason="a correction ingested before its claim is never applied")
# What each kept row renders as, S on or off (a visit or a stay never ends a state; S off invents no end).
TAGS = {
    "orig": "[since 2026-01-15]",
    "correction": "[since 2026-01-12]",
    "visit": "[2026-02-03]",
    "ambiguous": "",
    "negation": "[2026-03-01]",
}
COSINES = {"near": 0.9, "far": 0.3}


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize(("route", "cos"), [("summary", "near"), ("list", "near"), ("list", "far")])
@pytest.mark.parametrize("case", [*list(CASES)[:-1], pytest.param("backfill", marks=_BACKFILL_GAP)])
async def test_utterances_to_rendered_recall(db, monkeypatch, case, route, cos, s):
    episodes, active, retired = CASES[case]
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
        steps = [(await _active(heart, settings), list(calls))]
        await _sleep(heart, settings)  # interrupted: the budget is still spent
        steps.append((await _active(heart, settings), list(calls)))
        heart.facts._key_bucket = -1  # the hour rolls over: the budget is back
        await _sleep(heart, settings)
        steps.append((await _active(heart, settings), list(calls)))
        if case == "correction":
            # Near, the contradiction scan (which no key budget gates) replaces at write on either route. Far, only
            # the keys link the pair: the write defers, the interrupted sleep defers, the restored sleep replaces.
            deferred = cos == "far"
            judged = [("orig", "correction")]
            kept = ({"orig", "correction"}, []) if deferred else ({"correction"}, judged)
            assert steps == [kept, kept, ({"correction"}, judged)]
        elif case in ("visit", "negation"):
            assert [c for _a, c in steps] == [[], [], []]  # a point beside a state is never judged against it

        async with heart.db.session() as ses:
            rows = (await ses.execute(select(Fact).where(Fact.agent_id == settings.agent_id))).scalars().all()
        by_key = {_BY_TEXT[r.content]: r for r in rows}
        assert set(by_key) == set(episodes)  # every utterance stored once, nothing merged
        assert all((r.subject_key is not None) is (route == "list") for r in rows)  # the route that stored it
        assert {k for k, r in by_key.items() if r.active} == active, steps
        assert {k: _key_of(by_key, r.superseded_by) for k, r in by_key.items() if not r.active} == retired

        current = await _render(heart, settings, dates, None)
        as_of = await _render(heart, settings, dates, date(2026, 1, 13))
        for text_ in (current, as_of):
            for key in episodes:
                stored = SAID[key][1]
                assert (stored in text_) is (key in active), (key, text_)
                if key in active and TAGS[key]:
                    assert f"{stored} {TAGS[key]}" in text_, text_
    finally:
        async with db.session() as ses:
            for table in ("heart.facts", "heart.episodes", "nous_system.events", "brain.graph_edges"):
                await ses.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": settings.agent_id})
            await ses.commit()
        await heart.close()


def _key_of(by_key: dict, fact_id) -> str | None:
    return next((k for k, r in by_key.items() if r.id == fact_id), None)


async def _active(heart, settings) -> set[str]:
    async with heart.db.session() as ses:
        rows = (await ses.execute(select(Fact).where(Fact.agent_id == settings.agent_id))).scalars().all()
    return {_BY_TEXT[r.content] for r in rows if r.active}
