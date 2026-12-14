"""Exact-day dates, list route: a corrected start reuses the claim's conflict slot (live sample 2026-12-14).

The user states a move with its day, then corrects the day. Live, the list extractor gave the claim one attribute
name and the correction another (one for the residence, one for the move's date): two different full keys are never
one claim (``FactManager._correction_ok``), so the keyed correction path never paired them and the wrong start
stayed. With exact-day dates on, the extractor's prompt now lists the slots memory already holds for the subjects the
chunk names, so a correction can reuse its claim's slot, and only that.

No model is called. The list extractor is scripted to behave as live: it reuses ``residence`` only when the prompt
offers it, otherwise it names the slot ``move_date``; a statement about another attribute of the same subject keeps
its own key. Every other reply is scripted too, keyed on the prompt's text. The utterances are synthetic.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text

import nous.handlers as handlers_module
import nous.handlers.enumerative_extractor as enumerative_module
import nous.handlers.episode_summarizer as summarizer_module
import nous.handlers.sleep_handler as sleep_module
from nous.api.retrieval_pipeline import run_recall_pipeline
from nous.api.tools import _format_pipeline_text
from nous.config import Settings
from nous.handlers.enumerative_extractor import _EXTRACTION_PROMPT, EnumerativeExtractor, _extraction_prompt
from nous.handlers.episode_summarizer import EpisodeSummarizer
from nous.handlers.fact_extractor import FactExtractor
from nous.handlers.sleep_handler import SleepHandler
from nous.heart import Heart
from nous.heart.date_window import DateWindow
from nous.heart.schemas import EpisodeInput
from nous.storage.models import Fact
from tests.test_w_arrival_order_replay import _Embedder, _NoModel

CLAIM_UTT = "Big week: I moved to Tartu on April 22, and the place still smells of fresh paint."
FIX_UTT = "Let me fix one thing: I moved to Tartu on April 17, not April 22. The piano was delivered on the 22nd."
JOB_UTT = "Other news: I started a new job at a Tartu bakery on April 27."
# 25 other things about the user, said after the claim: its slot is then not among the user's newest 20
FILL_UTT = "Some notes about me for later: my items 0 to 24 are all blue mugs."
SAID_AT = {
    CLAIM_UTT: datetime(2026, 4, 24, 10, tzinfo=UTC),
    FILL_UTT: datetime(2026, 4, 26, 10, tzinfo=UTC),
    FIX_UTT: datetime(2026, 4, 28, 10, tzinfo=UTC),
    JOB_UTT: datetime(2026, 4, 29, 10, tzinfo=UTC),
}

CLAIM = "The user moved to Tartu on April 22."
PAINT = "The user's place in Tartu still smells of fresh paint."
FIX = "The user moved to Tartu on April 17 (2026), not April 22."
PIANO = "The user's piano was delivered in Tartu on April 22 (2026)."
JOB = "The user started a new job at a Tartu bakery on April 27 (2026)."
LIVES = "The user lives in Tartu, having moved there on April 22, 2026."  # the summary's profile candidate
FILLS = [f"The user's item {i} is a blue mug." for i in range(25)]
NAMES = {CLAIM: "claim", PAINT: "paint", FIX: "fix", PIANO: "piano", JOB: "job", LIVES: "lives"}
NAMES.update({t: f"fill{i}" for i, t in enumerate(FILLS)})


def _fact(content: str, subject: str, skey: str, akey: str, dates: dict) -> dict:
    out = {"content": content, "subject": subject, "subject_key": skey, "attribute_key": akey, "entities": ["Tartu"]}
    return {**out, "category": "concept", "confidence": 0.9, **dates}


def _offered(message: str) -> list[str]:
    return message.partition("<existing_keys>\n")[2].partition("\n</existing_keys>")[0].splitlines()


def _list_extractor(move: str, offers: dict):
    """The list extractor, plus ``offers``: the slots each utterance's prompt offered. ``move`` is the date field
    the move is stored with: "valid_from" (an open state, as the exact-day rule says) or "event_date" (a one-day
    point, as the live reply had it before the prompt named a move)."""

    async def call(**kw) -> dict:
        message = kw["user_message"]
        utt = next(u for u in SAID_AT if u in message)
        offers[utt] = _offered(message)
        if utt == CLAIM_UTT:
            facts = [
                _fact(CLAIM, "User", "user", "residence", {move: "2026-04-22"}),
                _fact(PAINT, "User", "user", "place_state", {}),
            ]
        elif utt == FIX_UTT:
            slot = "residence" if "user | residence" in offers[utt] else "move_date"
            facts = [
                _fact(FIX, "User", "user", slot, {move: "2026-04-17"}),
                _fact(PIANO, "User's piano", "user_piano", "delivery_date", {"event_date": "2026-04-22"}),
            ]
        elif utt == FILL_UTT:
            facts = [{**_fact(t, "User", "user", f"item_{i}", {}), "entities": []} for i, t in enumerate(FILLS)]
        else:  # another attribute of the same subject: offered the residence slot, it keeps its own key
            facts = [_fact(JOB, "User", "user", "employer", {"valid_from": "2026-04-27"})]
        return {"facts": facts}

    return call


async def _summarizer(_client, **kw) -> str:
    if CLAIM_UTT in kw["user_message"]:  # a profile state: the list route skips it when the list stored the same
        cand = {"subject": "User's residence", "content": LIVES, "category": "person", "valid_from": "2026-04-22"}
        return json.dumps({"summary": "The user moved to Tartu.", "key_points": [], "candidate_facts": [cand]})
    return json.dumps({"summary": "The user shared news.", "key_points": [], "candidate_facts": []})


CORRECTION = {
    "relation": "CORRECTION",
    "current_fact": "new",
    "confidence": 0.95,
    "corrected_claim": "2026-04-22",
    "corrected_to": "2026-04-17",
}
JUDGE = {("claim", "fix"): CORRECTION}  # (old, new) -> a faithful judge; any other pair is UNRELATED


def _model(calls: list):
    async def call(**kw) -> dict:
        if kw["tool_name"] == "classify_dedup":
            return {"verdict": "DISTINCT"}
        assert kw["tool_name"] == "classify_facts", kw["tool_name"]
        message = kw["user_message"]
        pair = tuple(n for _i, n in sorted((message.find(t), n) for t, n in NAMES.items() if t in message))
        calls.append(pair)
        return dict(JUDGE.get(pair, {"relation": "UNRELATED", "current_fact": "new", "confidence": 0.9}))

    return call


async def _sleep_judge(**kw) -> dict:
    if kw["tool_name"] == "merge_facts":
        return {"should_merge": False, "refuse_reason": "stub: different claims", "confidence": 0.9}
    return {"action": "KEEP_BOTH", "confidence": 0.9, "reason": "stub", "merged_content": ""}


def _vectors() -> dict[str, list[float]]:
    """Every fact on its own axis, far from the others (cosine 0.3): only keys link two rows."""
    out = {}
    for i, t in enumerate(NAMES, start=1):
        v = [0.0] * 1536
        v[0], v[i] = math.sqrt(0.3), math.sqrt(0.7)
        out[t] = v
    return out


class _Embed(_Embedder):
    async def embed_batch(self, texts: list[str], *, fail_fast: bool = False) -> list[list[float]]:
        return [await self.embed(t) for t in texts]


class _Dates:
    def __init__(self) -> None:
        self.day: date | None = None

    async def parse(self, _query: str, _today: date) -> DateWindow | None:
        return DateWindow(start=self.day, end=self.day) if self.day else None


async def _episode(heart: Heart, utterance: str, settings: Settings) -> None:
    transcript = f"User: {utterance}\n\nAssistant: Noted."
    ep = await heart.start_episode(EpisodeInput(summary=utterance[:40]))
    async with heart.db.session() as s:
        await s.execute(
            text("UPDATE heart.episodes SET started_at = :t WHERE id = :i"), {"t": SAID_AT[utterance], "i": ep.id}
        )
        await s.commit()
    summary = await EpisodeSummarizer(heart, None, settings, None, llm_client=object()).summarize_episode(
        ep.id, transcript, agent_id=settings.agent_id
    )
    assert summary is not None
    await FactExtractor(heart, settings, None, llm_client=_NoModel(), dedup_via_search=False).extract_and_store(
        summary=summary, episode_id=str(ep.id), transcript=transcript
    )


async def _render(heart: Heart, settings: Settings, dates: _Dates, day: date | None) -> tuple[str, set[str]]:
    dates.day = day
    brain = MagicMock(db=heart.db, agent_id=settings.agent_id)
    for name in ("neighbors", "query", "_query", "get_contradictions"):
        setattr(brain, name, AsyncMock(return_value=[]))
    on = f"on {day:%B} {day.day}, {day.year}" if day else ""
    query = f"Which city did the user live in {on}?" if day else "Where does the user live?"
    results, stats = await run_recall_pipeline(query, heart, brain, settings, limit=40, memory_types=["fact"])
    rendered = _format_pipeline_text(results, stats, ["fact"], temporal_render=True)
    return rendered, {NAMES[r.description] for r in results if r.description in NAMES}


async def _write_and_sleep(db, monkeypatch, s: bool, move: str, fill: bool = False):
    """Three episodes through the real handlers (four with ``fill``), then sleep with budget. Returns (heart,
    settings, dates, rows by name, judged pairs, slots offered per utterance); the caller deletes the agent's rows."""
    settings = Settings().model_copy(
        update={
            "agent_id": f"w-keys-{uuid4().hex[:12]}",
            "temporal_extraction_enabled": True,
            "temporal_intervals_enabled": True,
            "temporal_exact_day_dates_enabled": True,
            "temporal_render_enabled": True,
            "temporal_supersession_enabled": s,
            "temporal_read_intervals_enabled": True,
            "date_leg_enabled": True,
            "supersession_key_resolution_enabled": True,
            "extraction_enumerative_enabled": True,
            "enumerative_density_threshold": 0.0,
            "admission_control_enabled": False,
            "episode_chunks_enabled": False,
        }
    )
    heart = Heart(db, settings, embedding_provider=_Embed(_vectors()), owns_embeddings=False)
    dates = _Dates()
    heart.date_window_parser = dates
    calls: list = []
    offers: dict = {}
    monkeypatch.setattr(summarizer_module, "call_background_llm", _summarizer)
    monkeypatch.setattr(enumerative_module, "call_background_llm_structured", _list_extractor(move, offers))
    monkeypatch.setattr(handlers_module, "call_background_llm_structured", _model(calls))
    monkeypatch.setattr(sleep_module, "call_background_llm_structured", _sleep_judge)
    monkeypatch.setattr(heart.facts, "_llm", _NoModel())
    for utterance in SAID_AT:
        if fill or utterance != FILL_UTT:
            await _episode(heart, utterance, settings)
    brain = MagicMock()
    brain.emit_event = AsyncMock()
    sleep = SleepHandler(brain, heart, settings, MagicMock(), llm_client=_NoModel())
    stats: dict = {}
    assert await sleep._phase_resolve_contradictions(stats)
    assert await sleep._phase_sweep_key_conflicts(stats)
    async with heart.db.session() as ses:
        rows = (await ses.execute(select(Fact).where(Fact.agent_id == settings.agent_id))).scalars().all()
    by = {NAMES[r.content]: r for r in rows}
    # the profile state restates the list's open state: not stored beside it (live gate 2026-12-14, res-1|list);
    # beside a one-day point it is no verified duplicate and is kept (Codex round 7)
    lives = move == "event_date"
    assert set(by) == {n for n in NAMES.values() if (lives or n != "lives") and (fill or not n.startswith("fill"))}
    return heart, settings, dates, by, calls, offers


async def _cleanup(db, heart: Heart, agent_id: str) -> None:
    async with db.session() as ses:
        for table in ("heart.facts", "heart.episodes", "nous_system.events", "brain.graph_edges"):
            await ses.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": agent_id})
        await ses.commit()
    await heart.close()


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
@pytest.mark.parametrize("fill", [False, True], ids=["in_window", "outside_newest_20"])
async def test_list_route_correction_reuses_the_claims_slot(db, monkeypatch, s, fill):
    """``fill``: 25 newer slots of the same subject push the claim's slot out of the newest 20. The correction names
    the claim's city, an entity of the claim's row, so that slot is still offered; without it the correction would
    take a new key and the wrong start would stay."""
    heart, settings, dates, by, calls, offers = await _write_and_sleep(db, monkeypatch, s, "valid_from", fill)
    try:
        assert offers[CLAIM_UTT] == []  # nothing stored yet
        assert "user | residence" in offers[FIX_UTT] and "user | residence" in offers[JOB_UTT]
        assert len(offers[FIX_UTT]) <= 20
        assert (by["fix"].subject_key, by["fix"].attribute_key) == ("user", "residence")
        assert ("claim", "fix") in calls
        assert not by["claim"].active and by["claim"].superseded_by == by["fix"].id, calls
        assert (by["fix"].valid_from, by["fix"].valid_to, by["fix"].event_date) == (date(2026, 4, 17), None, None)
        # the controls: the piano (its own subject, on the claim's old day) and the job (another attribute of the same
        # subject, offered the residence slot) keep their own keys, are never judged and stay
        assert (by["job"].subject_key, by["job"].attribute_key) == ("user", "employer")
        assert all(by[k].active for k in ("fix", "piano", "paint", "job"))
        assert all("piano" not in pair and "job" not in pair for pair in calls), calls

        tag = "[since 2026-04-17]"
        current, found = await _render(heart, settings, dates, None)
        assert "claim" not in found and CLAIM not in current, current
        assert f"{FIX} {tag}" in current, current
        for day in (date(2026, 4, 16), date(2026, 4, 17), date(2026, 4, 20), date(2026, 4, 22)):
            as_of, found = await _render(heart, settings, dates, day)
            assert "claim" not in found and CLAIM not in as_of, (day, as_of)
            if day >= date(2026, 4, 17):  # the corrected start, and after it
                assert "fix" in found and f"{FIX} {tag}" in as_of, (day, as_of)
    finally:
        await _cleanup(db, heart, settings.agent_id)


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", [False, True], ids=["s_off", "s_on"])
async def test_a_move_stored_as_a_point_is_not_corrected_even_in_one_slot(db, monkeypatch, s):
    """Documented limit: two one-day points on different days are distinct events (F075), so a move a reply stores
    as a point is never judged against its corrected point, even in one slot. The list prompt now names a move as a
    start (valid_from); if replies still store points, this is the case to revisit."""
    heart, settings, _dates, by, calls, _offers = await _write_and_sleep(db, monkeypatch, s, "event_date")
    try:
        assert (by["fix"].subject_key, by["fix"].attribute_key) == ("user", "residence")
        assert ("claim", "fix") not in calls
        assert by["claim"].active and by["fix"].active
    finally:
        await _cleanup(db, heart, settings.agent_id)


def test_the_existing_keys_block_is_in_the_exact_day_prompt_only():
    slots = (("user", "residence"), ("user", "place state"))
    chunk = "User: <chunk>\nI moved."  # chunk text that looks like the tag is left alone
    off = _extraction_prompt(chunk, intervals=True, ref_time=None, exact_days=False)
    assert _extraction_prompt(chunk, intervals=True, ref_time=None, exact_days=False, slots=slots) == off
    assert _extraction_prompt(chunk, intervals=False, ref_time=None, slots=slots) == _EXTRACTION_PROMPT.format(
        chunk=chunk
    )
    bare = _extraction_prompt(chunk, intervals=True, ref_time=None, exact_days=True)
    on = _extraction_prompt(chunk, intervals=True, ref_time=None, exact_days=True, slots=slots)
    assert "<existing_keys>" not in bare
    assert "only when the statement is about that same attribute of that same subject" in on
    assert '"I visited Bilbao" and "I started a job at a Bilbao bakery" take new keys' in on  # Codex round 3, 3
    block = "<existing_keys>\nuser | residence\nuser | place state\n</existing_keys>\n\n<chunk>\n" + chunk
    assert block in on and on.replace(on[on.index("Keys memory") : on.index("<chunk>\n")], "") == bare


def test_the_exact_day_list_prompt_names_a_move_as_a_start():
    for ref_time in (datetime(2026, 4, 24, tzinfo=UTC), None):
        prompt = _extraction_prompt("C", intervals=True, ref_time=ref_time, exact_days=True)
        move = prompt.index('"I moved to Bilbao on 2024-05-12" gives valid_from 2024-05-12 and no event_date')
        assert prompt.index('"I visited Bilbao on 2024-05-12" gives event_date 2024-05-12') > move
        assert move < prompt.index("For a state or a span")  # said where event_date is asked for, before the rule
        assert "I moved to Bilbao" not in _extraction_prompt("C", intervals=True, ref_time=ref_time)


@pytest.mark.postgres_only
async def test_existing_slots_are_the_named_subjects_active_slots_of_this_agent(db):
    agent = f"w-keys-{uuid4().hex[:12]}"
    settings = Settings().model_copy(update={"agent_id": agent})
    heart = Heart(db, settings, embedding_provider=None, owns_embeddings=False)
    rows = [  # (agent, subject_key, attribute_key, active)
        (agent, "user", "residence", True),
        (agent, "user", "place state", True),
        (agent, "user", "old job", False),  # retired
        (agent, "office", "location", True),  # a subject the chunk does not name
        (agent, "user", None, True),  # no slot
        (f"{agent}-other", "user", "pet", True),  # another agent
    ]
    try:
        async with db.session() as ses:
            for i, (a, sk, ak, active) in enumerate(rows):
                ses.add(
                    Fact(
                        agent_id=a,
                        content=f"fact {i}",
                        subject_key=sk,
                        attribute_key=ak,
                        active=active,
                        learned_at=datetime(2026, 3, 1 + i, tzinfo=UTC),
                    )
                )
            await ses.commit()
        ex = EnumerativeExtractor(heart=heart, settings=settings, llm_client=None, embedder=None)
        subjects = await ex._keyed_subjects()
        assert subjects == {"user", "office"}
        assert await ex._existing_slots("User: I moved to Tartu.", subjects) == (
            ("user", "place state"),
            ("user", "residence"),
        )
        assert await ex._existing_slots("Nothing named here.", subjects) == ()
    finally:
        async with db.session() as ses:
            await ses.execute(text("DELETE FROM heart.facts WHERE agent_id LIKE :a"), {"a": f"{agent}%"})
            await ses.commit()
        await heart.close()


@pytest.mark.postgres_only
async def test_the_keyed_subjects_are_read_once_per_extraction(db, monkeypatch):
    """A long transcript is many chunks: the agent's keyed subjects are read once, the named subjects' slots per
    chunk; a subject stored by an earlier chunk is offered to the later ones."""
    agent = f"w-keys-{uuid4().hex[:12]}"
    settings = Settings().model_copy(
        update={
            "agent_id": agent,
            "temporal_extraction_enabled": True,
            "temporal_intervals_enabled": True,
            "temporal_exact_day_dates_enabled": True,
            "enumerative_density_threshold": 0.0,
            "episode_chunk_size": 120,
            "episode_chunk_overlap": 0,
            "episode_chunk_min_transcript_chars": 10,
            "admission_control_enabled": False,
        }
    )
    heart = Heart(db, settings, embedding_provider=None, owns_embeddings=False)
    offers: list = []

    async def extract(**kw) -> dict:
        offers.append(_offered(kw["user_message"]))
        if len(offers) > 1:
            return {"facts": []}
        return {"facts": [_fact("The kiln is in the shed.", "Kiln", "kiln", "location", {})]}

    statements: list = []

    def count(_conn, _cursor, statement, *_a) -> None:
        statements.append(statement)

    monkeypatch.setattr(enumerative_module, "call_background_llm_structured", extract)
    event.listen(heart.db.engine.sync_engine, "before_cursor_execute", count)
    try:
        transcript = "User: The kiln is in the shed, next to the bikes.\n\n" + "User: The kiln heats up slowly. " * 8
        ex = EnumerativeExtractor(heart=heart, settings=settings, llm_client=object(), embedder=None)
        ep = await heart.start_episode(EpisodeInput(summary="kiln"))
        await ex.process_transcript(transcript, ep.id)
        scans = [q for q in statements if "SELECT DISTINCT heart.facts.subject_key" in q]
        assert len(offers) >= 2 and len(scans) == 1, (len(offers), scans)
        assert offers[0] == [] and all(o == ["kiln | location"] for o in offers[1:]), offers
    finally:
        event.remove(heart.db.engine.sync_engine, "before_cursor_execute", count)
        async with db.session() as ses:
            for table in ("heart.facts", "heart.episodes"):
                await ses.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": agent})
            await ses.commit()
        await heart.close()
