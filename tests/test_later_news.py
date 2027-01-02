"""Exercise both questions, durable checkpoints and actual chat and recall writers."""

import json
import re
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from test_dreaming import events, populate, service, sql  # noqa: F401
from test_more_facts import PERSON, QUERY, add, engine, turn  # noqa: F401

from nous.api.call_outcome import CallOutcome
from nous.api.retrieval_pipeline import PipelineResult, PipelineStats
from nous.api.tools import ToolDispatcher, create_nous_tools
from nous.autonomy.store import AutonomyStore
from nous.heart import later_news as news
from nous.observability.retrieval_logger import RetrievalLogger
from nous.storage.models import Fact

pytestmark = pytest.mark.postgres_only
UPDATE = "The monthly rent is now 1500."
OLD = "Rent was 1200."
WHY = "private model explanation"


def setting(d, value):
    AutonomyStore(None, d.settings)._set("later_news_mode", value)


@pytest.fixture
async def night(service):  # noqa: F811
    d = service
    assert d.settings.later_news_mode == "off"
    original = d.client.call
    d.questions = []

    async def capture(payload, call_context):
        d.questions.append(payload["system"][1]["text"])
        assert call_context.purpose == "later_news"
        return await original(payload, call_context)

    d.client.call = capture
    yield d
    await sql(d, "DELETE FROM heart.later_news_attempts WHERE agent_id=:agent")


async def seed(d, engine, known=False):  # noqa: F811
    dependent = await add(engine, PERSON, category="technical")
    changed = await add(engine, OLD)
    await sql(d, "UPDATE heart.facts SET learned_at=now()-interval '40 days' WHERE agent_id=:agent")
    update = await add(engine, UPDATE)
    if known:
        async with d.db.session() as session:
            row = await session.get(Fact, UUID(changed))
            row.active, row.superseded_by, row.deactivation_reason = False, UUID(update), "superseded"
            await session.commit()

    def answer(prompt):
        def number(s):
            return int(re.search(r"(\d+)\. " + re.escape(s), prompt)[1])

        if "Older notes:" in prompt:
            return {"notes": [] if known else [number(OLD), True, 500]}
        return {"notes": [{"n": number(PERSON), "why": WHY}, {"n": 0}]}

    d.client.result = answer
    return dependent, changed, update


@pytest.mark.parametrize("known", [True, False])
async def test_two_questions_and_no_repeat(night, engine, known):  # noqa: F811
    d = night
    ids = await seed(d, engine, known)
    setting(d, "shadow")
    assert await news.find_during_sleep(d) == dict(outcome="ok", calls=2, failed=0)
    assert d.questions == [news.CHANGES, news.DEPENDENCIES]
    assert (OLD in d.client.calls[0][1]) != known
    assert d.client.calls[1][1].startswith("Old note (")
    assert d.client.calls[1][1].endswith(
        f"Other notes:\n1. {PERSON} ({(datetime.now(UTC) - timedelta(days=40)).date()})"
    )
    rows = (await sql(d, "SELECT * FROM heart.later_news WHERE agent_id=:agent")).all()
    assert len(rows) == (1 if known else 2)
    [link] = [r for r in rows if r.dependent_id]
    assert (str(link.dependent_id), str(link.changed_id), str(link.news_id)) == ids and WHY not in str(rows)
    assert (await news.find_during_sleep(d))["calls"] == 0


async def test_modes_and_recall(night, engine, monkeypatch):  # noqa: F811
    d = night
    dep, changed, update = await seed(d, engine)
    log = RetrievalLogger(candidate_sample_rate=1.0)
    monkeypatch.setattr("nous.cognitive.context.get_active_retrieval_logger", lambda: log)
    monkeypatch.setattr("nous.api.tools.get_active_retrieval_logger", lambda: log)
    with monkeypatch.context() as m:

        async def fail(*args):
            pytest.fail("unexpected read")

        m.setattr(news, "choose", fail)
        assert (await news.find_during_sleep(d))["calls"] == 0
        off = await turn(engine)
    assert not await events(d, "later_news") and not d.client.calls
    setting(d, "shadow")
    assert (await news.find_during_sleep(d))["calls"] == 2
    watch = await turn(engine)
    assert watch.system_prompt == off.system_prompt and UPDATE not in off.system_prompt
    [event] = await events(d, "later_news")
    assert event["links"] == [dict(dependent_id=dep, changed_id=changed, news_id=update, present=False)]
    assert UPDATE not in json.dumps(event) and event["retrieval_id"] == watch.retrieval_trace.id
    setting(d, "on")
    live = await turn(engine)
    assert live.system_prompt.count(UPDATE) == 1 and WHY not in live.system_prompt
    assert live.shown_facts == [*off.shown_facts, (update, UPDATE, True)]
    assert live.retrieval_trace.to_dict()["n_rendered"] == off.retrieval_trace.to_dict()["n_rendered"] + 1
    assert UPDATE not in (await turn(engine, background=True)).system_prompt
    await turn(engine, without_memory=True)
    # Fix the ranked input. The dispatcher, lookup, writer and outcome remain real.
    hit = PipelineResult(id=UUID(dep), type="fact", description=PERSON, score=0.9)
    monkeypatch.setattr(
        "nous.api.retrieval_pipeline.run_recall_pipeline", AsyncMock(return_value=([hit], PipelineStats()))
    )
    dispatcher = ToolDispatcher()
    tools = create_nous_tools(engine._brain, engine._heart, d.settings)
    dispatcher.register("recall_deep", tools["recall_deep"], {})
    outcome = CallOutcome()
    args = dict(query=QUERY, memory_types=["fact"], limit=1)
    result, error = await dispatcher.dispatch("recall_deep", args, session_id="chat", turn_number=1, outcome=outcome)
    assert not error and result.count(UPDATE) == 1 and "=== Later news ===" in result
    assert (update, UPDATE) in outcome.facts
    result, error = await dispatcher.dispatch("recall_deep", args, session_id="task", is_background=True)
    assert not error and UPDATE not in result
    assert len(await events(d, "later_news")) == 3
    monkeypatch.setattr(news, "_LOOKUP", text("SELECT 1/0"))
    assert (await turn(engine)).system_prompt == off.system_prompt


async def test_newest_first_failures_no_changes_and_three_days(night):
    d = night
    setting(d, "on")
    await populate(d, 8)

    def answer(prompt):
        n = len(d.client.calls)
        if n == 1:
            raise TimeoutError()
        if n == 2:
            return {"notes": []}
        return {"notes": "bad"} if n == 3 else {"notes": [99, True, -1]}

    d.client.result = answer
    assert await news.find_during_sleep(d) == dict(outcome="failed", failed=4, calls=5)
    assert all(q == news.CHANGES for q in d.questions)
    for i, (_, p) in enumerate(d.client.calls):
        assert p.splitlines()[0].endswith(f": Note {i}")
    assert (await news.find_during_sleep(d))["calls"] == 2
    for expected in (3, 3, 0):
        await sql(
            d, "UPDATE heart.later_news_attempts SET started_at=started_at-interval '1 day' WHERE agent_id=:agent"
        )
        assert (await news.find_during_sleep(d))["calls"] == expected
        if expected:
            assert (await news.find_during_sleep(d))["calls"] == 3
    assert not (await sql(d, "SELECT * FROM heart.later_news WHERE agent_id=:agent")).all()


async def test_interruption_and_budget_resume_second_question(night, engine):  # noqa: F811
    d = night
    setting(d, "on")
    await seed(d, engine)

    async def chat():
        assert (
            await sql(d, "SELECT outcome FROM heart.later_news_attempts WHERE agent_id=:agent")
        ).scalar_one() == "started"
        d.chat_count += 1

    d.client.wait = chat
    assert (await news.find_during_sleep(d))["outcome"] == "interrupted"
    d.client.wait = None
    await sql(
        d,
        """INSERT INTO heart.later_news_attempts (agent_id,news_id,news_hash,outcome)
      SELECT :agent,gen_random_uuid(),'','ok' FROM generate_series(1,399)""",
    )
    assert (await news.find_during_sleep(d))["calls"] == 0
    await sql(
        d,
        """UPDATE heart.later_news_attempts SET started_at=now()-interval '25 hours'
        WHERE agent_id=:agent AND length(news_hash)=0""",
    )
    assert (await news.find_during_sleep(d))["calls"] == 1
    assert d.questions == [news.CHANGES, news.DEPENDENCIES]


async def test_latest_news_replacement_cycle_removal_and_hash_checks(night, engine):  # noqa: F811
    d = night
    setting(d, "on")
    dep, changed, update = await seed(d, engine)
    await news.find_during_sleep(d)

    async def choose(*ids):
        return await news.choose(d.db, d.agent, [dep, *ids], engine.render_news)

    result = await choose(update)
    assert not result.facts and result.links[0]["present"]
    assert not (await news.choose(d.db, "other-" + d.agent, [dep], engine.render_news)).facts
    first = await add(engine, "First successor")
    last = await add(engine, "Latest successor")
    async with d.db.session() as s:
        rows = [await s.get(Fact, UUID(fid)) for fid in (dep, changed, update, first, last)]
        for row in rows[:3]:
            original = row.content
            row.content += " edited"
            await s.commit()
            assert not (await choose()).facts
            row.content = original
            await s.commit()
        for a, b in [(rows[2], rows[3]), (rows[3], rows[4])]:
            a.superseded_by = b.id
            a.active = False
        await s.commit()
        assert (await choose()).facts[0].content == "Latest successor"
        rows[4].content = "Latest edited"
        await s.commit()
        assert (await choose()).facts[0].content == "Latest edited"
        rows[4].active = False
        await s.commit()
        assert not (await choose()).facts
        rows[4].superseded_by = rows[2].id
        await s.commit()
        assert not (await choose()).facts
        foreign = Fact(id=uuid4(), agent_id="other-" + d.agent, content="Private note")
        s.add(foreign)
        await s.flush()
        rows[4].superseded_by = foreign.id
        await s.commit()
        try:
            assert not (await choose()).facts
        finally:
            rows[4].superseded_by = None
            await s.flush()
            await s.delete(foreign)
            await s.commit()


async def test_order_deduplication_and_separate_room(night, engine):  # noqa: F811
    d = night
    ids = await populate(d, 20)
    async with d.db.session() as session:
        for i in range(10):
            for j in [0, 1] if i == 0 else [max(0, i - 1)]:
                await session.execute(
                    text("""
                    INSERT INTO heart.later_news (agent_id,news_id,news_hash,changed_id,changed_hash,
                                                  dependent_id,dependent_hash)
                    SELECT n.agent_id,n.id,sha256(convert_to(n.content,'UTF8')),
                           c.id,sha256(convert_to(c.content,'UTF8')),
                           f.id,sha256(convert_to(f.content,'UTF8'))
                    FROM heart.facts n, heart.facts c, heart.facts f WHERE n.id=:n AND c.id=:c AND f.id=:f
                """),
                    dict(n=ids[j], c=ids[9], f=ids[i + 10]),
                )
        await session.commit()
    chosen = await news.choose(d.db, d.agent, ids[10:], engine.render_news)
    assert [row.id for row in chosen.facts] == ids[:6]
    assert not (await news.choose(d.db, d.agent, ids[:1], engine.render_news)).facts
    chosen = await news.choose(d.db, d.agent, reversed(ids[10:]), lambda note: note.content.ljust(799))
    assert [row.id for row in chosen.facts] == [ids[8], ids[7]]
    assert len("\n".join(chosen.lines)) == 1599


@pytest.mark.parametrize("during", ["first", "second"])
async def test_edit_or_deletion_during_model_request(night, engine, during):  # noqa: F811
    d = night
    setting(d, "on")
    dep, changed, update = await seed(d, engine)

    async def change():
        async with d.db.session() as s:
            if len(d.questions) == 1 and during == "first":
                (await s.get(Fact, UUID(changed))).content = "Correction"
            if len(d.questions) == 2 and during == "second":
                await s.delete(await s.get(Fact, UUID(dep)))
            await s.commit()

    d.client.wait = change
    stats = await news.find_during_sleep(d)
    assert stats["outcome"] == "ok" and stats["calls"] == (1 if during == "first" else 2)
    assert not (await sql(d, "SELECT * FROM heart.later_news WHERE agent_id=:agent AND dependent_id IS NOT NULL")).all()


@pytest.mark.parametrize("prior", ["dreaming", "shelf_life", "neither"])
async def test_phase_after_labeling_honors_prior_interruptions(night, engine, monkeypatch, prior):  # noqa: F811
    from test_sleep_handler import _make_event, _make_sleep_handler, _mock_settings

    d = night
    setting(d, "on")
    await seed(d, engine)
    settings = _mock_settings(dreaming_mode="on", shelf_life_mode="on", later_news_mode="on")
    handler, _, heart, bus, _ = _make_sleep_handler(settings=settings)
    heart.dreaming = d

    def outcome(name):
        return AsyncMock(return_value=dict(outcome="interrupted" if name == prior else "ok"))

    monkeypatch.setattr(d, "sleep", outcome("dreaming"))
    monkeypatch.setattr("nous.heart.shelf_life.label_during_sleep", outcome("shelf_life"))

    async def run_phase(name, work):
        if name in ("dreaming", "shelf_life", "later_news"):
            return await work()
        return False

    monkeypatch.setattr(handler, "_run_phase", run_phase)
    await handler._run_sleep(_make_event("sleep_started"))
    stats = bus.emit.call_args[0][0].data
    if prior == "neither":
        assert stats["phases_completed"][-3:] == ["dreaming", "shelf_life", "later_news"]
        assert stats["later_news"]["calls"] == 2
    else:
        assert "later_news" not in stats and not d.client.calls


async def test_nearest_candidates_use_statement_time_and_limit_content(night):
    d = night
    setting(d, "on")
    ids = await populate(d, 45)
    now = datetime.now(UTC)
    async with d.db.session() as session:
        row = await session.get(Fact, ids[0])
        row.content = "x" * 401
        row.mentioned_at = now - timedelta(days=10)
        for i in range(1, 45):
            older = await session.get(Fact, ids[i])
            older.learned_at = now - timedelta(days=50)
            if i == 1:
                older.mentioned_at = now - timedelta(days=2)
        await session.commit()
    d.client.result = {"notes": []}
    assert (await news.find_during_sleep(d))["calls"] == 1
    [(model, prompt)] = d.client.calls
    assert model == "claude-haiku-5-5"
    assert prompt.splitlines()[:3] == [f"New note ({row.mentioned_at.date()}): " + "x" * 400, "", "Older notes:"]
    lines = prompt.splitlines()[3:]
    assert len(lines) == 40
    assert {int(line.split("Note ")[1].split()[0]) for line in lines} == set(range(2, 42))
    async with d.db.session() as session:
        (await session.get(Fact, ids[0])).content = "x" * 400 + "y"
        await session.commit()
    assert (await news.find_during_sleep(d))["calls"] == 1
