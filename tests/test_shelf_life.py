"""Synthetic notes, real PostgreSQL and a scripted provider."""

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_dreaming import enable, events, populate, service, sql, wide_choice  # noqa: F401
from test_more_facts import PERSON, QUERY, add, engine, mode, turn  # noqa: F401

from nous.api.tools import create_nous_tools
from nous.autonomy.store import AutonomyStore
from nous.heart import shelf_life as shelf
from nous.heart.dreaming import PICKER
from nous.observability.retrieval_logger import RetrievalLogger
from nous.storage.models import Fact

pytestmark = pytest.mark.postgres_only


def setting(d, value):
    AutonomyStore(None, d.settings)._set("shelf_life_mode", value)


@pytest.fixture
async def night(service):  # noqa: F811
    d = service
    assert d.settings.shelf_life_mode == "off"
    d.client.result = {"notes": [{"n": i, "life": "days"} for i in range(1, 41)]}
    yield d
    await sql(d, "DELETE FROM heart.shelf_life_batches WHERE agent_id=:agent")


async def label_old(d, value="on"):
    setting(d, value)
    await sql(d, "UPDATE heart.facts SET learned_at=now()-interval '60 days' WHERE agent_id=:agent")
    return await shelf.label_during_sleep(d, lambda: False)


@pytest.mark.parametrize("life, limit", shelf.DAYS.items())
def test_age(life, limit):
    today = date(2026, 9, 10)
    cutoff = datetime.combine(today - timedelta(days=limit), datetime.min.time(), UTC)
    older = cutoff - timedelta(days=1)
    assert shelf.mark_age(life, today, cutoff) is None
    assert shelf.mark_age(life, today, older) == limit + 1
    assert shelf.mark_age(life, today, cutoff, older) == limit + 1
    assert shelf.mark_age(life, today, older, cutoff) is None
    assert shelf.mark_age(life, today, older, older, cutoff) is None
    assert shelf.mark_age("always", today, older) is None


async def test_regular_and_recall_modes(night, engine, monkeypatch):  # noqa: F811
    d = night
    log = RetrievalLogger(candidate_sample_rate=1.0)
    monkeypatch.setattr("nous.cognitive.context.get_active_retrieval_logger", lambda: log)
    monkeypatch.setattr("nous.api.tools.get_active_retrieval_logger", lambda: log)
    fid = await add(engine, PERSON, category="technical")
    await sql(d, "UPDATE heart.facts SET learned_at=now()-interval '60 days' WHERE agent_id=:agent")
    # Fail the test if the disabled path even tries a label lookup.
    with monkeypatch.context() as m:
        m.setattr(shelf, "_READ", text("SELECT 1/0"))
        m.setattr(shelf.logger, "warning", lambda *args: pytest.fail("unexpected label read"))
        assert not (await shelf.label_during_sleep(d, lambda: False))["calls"]
        off = await turn(engine)
        assert PERSON in off.system_prompt and not d.client.calls and not await events(d, "note_marks")
    assert (await label_old(d, "shadow"))["calls"] == 1
    watch = await turn(engine, turn_number=1)
    assert off.system_prompt == watch.system_prompt
    [event] = await events(d, "note_marks")
    assert event == dict(
        mode="shadow",
        retrieval_id=watch.retrieval_trace.id,
        turn_number=1,
        written=1,
        marks=[dict(fact_id=fid, life="days", age=60)],
    )
    setting(d, "on")
    live = await turn(engine, turn_number=2)
    assert live.system_prompt.replace(shelf.MARK, "") == off.system_prompt
    assert live.system_prompt.count(shelf.MARK) == 1
    assert live.shown_facts == off.shown_facts == [(fid, PERSON, True)]
    recall = create_nous_tools(engine._brain, engine._heart, d.settings)["recall_deep"]
    result = await recall(query=QUERY, memory_types=["fact"], _session_id="chat", _turn_number=2)
    result = result["content"][0]["text"]
    assert result.count(shelf.MARK) == 1 and PERSON in result
    _, chat, tool = await events(d, "note_marks")
    assert tool["retrieval_id"] and tool["retrieval_id"] != chat["retrieval_id"]
    assert tool["marks"] == chat["marks"] == event["marks"]
    assert PERSON not in json.dumps(tool)

    monkeypatch.setattr(shelf, "_READ", text("SELECT 1/0"))
    async with d.db.session() as session:
        plain = await turn(engine, session=session)
        assert await session.scalar(text("SELECT 1")) == 1
        assert plain.system_prompt == off.system_prompt


@pytest.mark.parametrize("section", ["User Profile", "Session Profile", "Dreaming", "Wide"])
async def test_other_writers(night, engine, section):  # noqa: F811
    d = night
    note = PERSON if "Profile" in section else "The workshop has a step at the door."
    fid = await add(engine, note)
    await label_old(d)
    if section == "User Profile":
        d.settings.context_budget_overrides["user_profile"] = 400
        d.settings.profile_core_enabled = False
    elif section == "Session Profile":
        mode(engine, "on")
    else:
        enable(d, "on")
        wide_choice(d, "on" if section == "Wide" else "off")
        d.client.result = {"notes": [1]}
    answer = await turn(engine)
    target = section if "Profile" in section else "Relevant Facts"
    assert note + shelf.MARK in next(s.content for s in answer.sections if s.label == target)
    assert answer.system_prompt.count(shelf.MARK) == 1
    assert answer.shown_facts == [(fid, note, True)]
    [event] = await events(d, "note_marks")
    assert event["marks"] == [dict(fact_id=fid, life="days", age=60)]


async def test_eligibility_and_changes(night, engine):  # noqa: F811
    d = night
    ids = await populate(d, 9)
    async with d.db.session() as session:
        rows = [await session.get(Fact, fid) for fid in ids]
        rows[0].category = "rule"
        rows[1].category = "preference"
        rows[2].tags = ["profile_core"]
        rows[3].event_date = date.today()
        rows[4].valid_to = date.today()
        rows[5].active = False
        rows[6].superseded_by = ids[7]
        await session.commit()
    await label_old(d)
    assert len(d.client.calls) == 1
    prompt = d.client.calls[0][1]
    assert all(f"Note {i}" not in prompt for i in range(7))
    assert "Note 7" in prompt and "Note 8" in prompt
    marks = shelf.NoteMarks(engine._heart, "on")
    await marks.load(rows)
    assert marks.tag(ids[7], "superseded") == ""
    assert marks.tag(ids[7]) == shelf.MARK
    marks = shelf.NoteMarks(engine._heart, "on")
    await marks.load([SimpleNamespace(id=ids[7], content="old version")])
    assert not marks.due
    await sql(d, "UPDATE heart.facts SET content=content||' edited' WHERE agent_id=:agent")
    marks = shelf.NoteMarks(engine._heart, "on")
    await marks.load(rows)
    assert not marks.due
    assert (await shelf.label_during_sleep(d, lambda: False))["calls"] == 1
    await sql(d, "UPDATE heart.facts SET last_confirmed=now() WHERE agent_id=:agent")
    marks = shelf.NoteMarks(engine._heart, "on")
    await marks.load(rows)
    assert not marks.due


async def test_reservations_rolling_limit_interrupt_and_resume(night, engine):  # noqa: F811
    from nous.cognitive.layer import CognitiveLayer

    d = night
    setting(d, "shadow")
    ids = await populate(d, 42)
    layer = CognitiveLayer(engine._brain, engine._heart, d.settings, identity_prompt="Assistant")
    foreign = uuid4()
    async with d.db.session() as session:
        session.add(Fact(id=foreign, agent_id="other-" + d.agent, content="Private"))
        (await session.get(Fact, ids[0])).content = "x" * 401
        await session.commit()
    try:

        async def chat():
            assert (await sql(d, "SELECT count(*) FROM heart.shelf_life_batches WHERE agent_id=:agent")).scalar() == 1
            await layer.pre_turn(
                d.agent, uuid4().hex, "hello", context_kind="interactive", skip_episode=True, without_memory=True
            )

        d.client.wait = chat
        assert await shelf.label_during_sleep(d, lambda: d.chat_count) == {"outcome": "interrupted", "calls": 1}
        [call] = d.client.calls
        assert call == (
            PICKER,
            shelf.PROMPT + "\n\n1. " + "x" * 400 + "\n" + "\n".join(f"{i + 1}. Note {i}" for i in range(1, 40)),
        )
        d.client.wait = None
        await sql(
            d,
            """INSERT INTO heart.shelf_life_batches (agent_id, fact_ids,content_hashes)
             SELECT :agent,'{}','{}' FROM generate_series(1,299)""",
        )
        assert not (await shelf.label_during_sleep(d, lambda: False))["calls"]
        await sql(
            d,
            """UPDATE heart.shelf_life_batches SET started_at=now()-interval '25 hours'
                         WHERE agent_id=:agent AND cardinality(fact_ids)>0""",
        )
        assert (await shelf.label_during_sleep(d, lambda: False))["calls"] == 1
        assert d.client.calls[-1][1].endswith("1. Note 40\n2. Note 41")
        assert (await sql(d, "SELECT count(*) FROM heart.fact_shelf_life WHERE agent_id=:agent")).scalar() == 42
        assert not (await sql(d, "SELECT count(*) FROM heart.dream_batches WHERE agent_id=:agent")).scalar()
    finally:
        async with d.db.session() as session:
            await session.delete(await session.get(Fact, foreign))
            await session.commit()


async def test_partial_answers_three_days_per_version(night):
    d = night
    setting(d, "on")
    await populate(d, 3)
    d.client.result = {"notes": [{"n": 1, "life": "months"}, {"n": 2, "life": []}, {"n": True, "life": "weeks"}]}
    assert (await shelf.label_during_sleep(d, lambda: False))["calls"] == 1
    assert (await sql(d, "SELECT life FROM heart.fact_shelf_life WHERE agent_id=:agent")).scalar_one() == "months"
    d.client.result = {"notes": []}
    for calls in (1, 1, 0):
        await sql(d, "UPDATE heart.shelf_life_batches SET started_at=started_at-interval '1 day' WHERE agent_id=:agent")
        assert (await shelf.label_during_sleep(d, lambda: False))["calls"] == calls
        assert d.client.calls[-1][1].endswith("1. Note 1\n2. Note 2")
    await sql(d, "UPDATE heart.facts SET content='New' WHERE agent_id=:agent AND content='Note 1'")
    assert (await shelf.label_during_sleep(d, lambda: False))["calls"] == 1
    assert d.client.calls[-1][1].endswith("1. New")


async def test_date_budget_and_quotable_text(night, engine):  # noqa: F811
    d = night
    fid = await add(engine, "short")
    await label_old(d)
    note = SimpleNamespace(id=fid, content="short", mentioned_at=datetime(2026, 3, 2, tzinfo=UTC), confidence=0.8)
    marks = shelf.NoteMarks(engine._heart, "on")
    await marks.load([note])
    shown = []
    line = engine._format_facts([note], marks=marks, shown=shown, dated=True, said_date=True)
    assert line == "- short [said 2026-03-02] [may have changed] [confidence: 0.80]"
    assert shown == [(fid, "short", True)]
    assert engine._format_facts([note], marks=marks, shown=[], budget_tokens=4) == "- short..."


async def test_forgotten_note_mark_follows_its_own_date(night, engine):  # noqa: F811
    d = night
    fid = await add(engine, "The workshop has a step at the door.")
    await label_old(d)
    await sql(d, "UPDATE heart.facts SET active=false, deactivation_reason='stale' WHERE agent_id=:agent")
    enable(d, "on")
    AutonomyStore(None, d.settings)._set("forgotten_notes_mode", "on")
    d.client.result = {"notes": [1]}
    result = await turn(engine)
    day = datetime.now(UTC).date() - timedelta(days=60)
    assert f" ({day}){shelf.MARK}" in result.system_prompt
    assert result.system_prompt.count(shelf.MARK) == 1
    [event] = await events(d, "note_marks")
    assert event["marks"] == [dict(fact_id=fid, life="days", age=60)]
