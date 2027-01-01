"""Live and watch-only fact recall with real vector and full-text searches."""

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text

from nous.autonomy.store import AutonomyStore
from nous.brain.brain import Brain
from nous.cognitive.context import ContextEngine
from nous.cognitive.intent import IntentClassifier, IntentSignals
from nous.cognitive.schemas import FrameSelection
from nous.heart import Heart
from nous.heart.facts import _TRACK_ACCESS_TASKS
from nous.observability import retrieval_logger
from nous.storage.models import Event, Fact

FRAME = FrameSelection(frame_id="question", frame_name="Question", match_method="pattern", confidence=0.9)
QUERY = "Where does Elise keep the climbing ropes for winter training?"
PERSON = "Elise teaches climbing on Thursdays and stores her gear in the gym."
CORE = "Elise plays the cello with the local orchestra."


@pytest.mark.parametrize("hints,normal", [({}, 5), ({"episode": 1.0}, 3), ({"fact": 1.0}, 8)])
def test_plan_changes_only_fact_limit_and_honors_skips(settings, hints, normal):
    config = settings.model_copy()
    classifier = IntentClassifier(config)
    signals = IntentSignals(frame_type="question", is_question=True, topic_keywords=["Elise"], memory_type_hints=hints)

    def limits():
        return {q.memory_type: q.limit for q in classifier.plan_retrieval(signals).queries}

    assert config.more_facts_mode == "shadow"
    old = limits()
    assert old["fact"] == normal
    config.more_facts_mode = "off"
    assert limits() == old
    config.more_facts_mode = "on"
    assert limits() == {**old, "fact": 8}
    signals.is_greeting = True
    assert "fact" in classifier.plan_retrieval(signals).skip_types


@pytest.fixture
async def engine(db, settings, mock_embeddings):
    agent = "more-" + uuid4().hex[:12]
    async with db.session() as s:
        await s.execute(text("INSERT INTO nous_system.agents (id,name) VALUES (:id, 'Test')"), {"id": agent})
        await s.commit()
    cfg = settings.model_copy(
        update=dict(
            agent_id=agent,
            profile_intent_leg_enabled=True,
            profile_intent_leg_budget=1,
            profile_intent_leg_limit=1,
            profile_intent_leg_min_score=1.0,
            profile_core_enabled=True,
            profile_core_probation_days=0,
            proc_selection_graph_primary=False,
            temporal_context_enabled=False,
            context_budget_overrides={"user_profile": 0, "decisions": 0, "episodes": 0, "procedures": 0, "facts": 1200},
        )
    )
    brain = Brain(db, cfg, mock_embeddings)
    heart = Heart(db, cfg, mock_embeddings)
    try:
        yield ContextEngine(brain, heart, cfg)
    finally:
        await heart.close()
        await asyncio.gather(*_TRACK_ACCESS_TASKS)
        await brain.close()
        async with db.session() as s:
            for table in (Event, Fact):
                await s.execute(delete(table).where(table.agent_id == agent))
            await s.execute(text("DELETE FROM nous_system.agents WHERE id=:id"), {"id": agent})
            await s.commit()


def mode(engine, value):
    AutonomyStore(None, engine._settings)._set("more_facts_mode", value)


def plan(engine, query=QUERY):
    classifier = IntentClassifier(engine._settings)
    return classifier.plan_retrieval(classifier.classify(query, FRAME), query)


async def turn(engine, query=QUERY, **kwargs):
    return await engine.build(
        engine._settings.agent_id, "chat", query, FRAME, retrieval_plan=plan(engine, query), **kwargs
    )


async def add(engine, content=PERSON, category="person", core=False, rank=0):
    # Pin order with controlled angles to the very vector this plan will search for.
    query = next(q.query_text for q in plan(engine).queries if q.memory_type == "fact")
    vector = await engine._brain.embeddings.embed(query)
    vector[0] += rank * 0.02
    row = Fact(
        agent_id=engine._settings.agent_id,
        content=content,
        category=category,
        subject=str(uuid4()),
        embedding=vector,
        tags=["profile_core"] if core else [],
    )
    async with engine._heart.db.session() as s:
        s.add(row)
        await s.commit()
        return str(row.id)


async def events(engine):
    await asyncio.gather(*engine._heart._more_facts_tasks)
    async with engine._heart.db.session() as s:
        return list(
            await s.scalars(
                select(Event.data)
                .where(Event.agent_id == engine._settings.agent_id, Event.event_type == "more_facts")
                .order_by(Event.created_at)
            )
        )


@pytest.mark.postgres_only
class TestMoreFacts:
    async def test_shadow_is_invisible_and_the_next_turn_obeys_on(self, engine, monkeypatch):
        # The prompt includes a clock down to the minute.
        now = datetime.now(UTC)

        class FrozenClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        monkeypatch.setattr("nous.cognitive.context.datetime", FrozenClock)
        fid = await add(engine)
        mode(engine, "off")
        baseline = await turn(engine)
        assert PERSON not in baseline.system_prompt and not await events(engine)
        mode(engine, "shadow")
        log = retrieval_logger.RetrievalLogger(candidate_sample_rate=1.0)
        monkeypatch.setattr("nous.cognitive.context.get_active_retrieval_logger", lambda: log)
        before = await turn(engine)
        assert before.system_prompt == baseline.system_prompt
        assert before.shown_facts == baseline.shown_facts
        rows = await events(engine)
        assert len(rows) == 1
        data = rows[0]
        assert set(data) == {"added", "count", "estimated_tokens", "turn_kind", "elapsed_ms"}
        assert data["added"] == {"facts": [], "session_profile": [fid]}
        assert data["count"] == 1 and data["estimated_tokens"] > 0 and data["elapsed_ms"] >= 0
        assert data["turn_kind"] == "chat" and "Elise" not in json.dumps(data)
        assert fid not in json.dumps(before.retrieval_trace.to_dict(), default=str)
        await asyncio.gather(*_TRACK_ACCESS_TASKS)
        async with engine._heart.db.session() as s:
            row = await s.get(Fact, fid)
            assert row.recall_count == 0 and row.last_recalled_at is None
        mode(engine, "on")
        expanded = await turn(engine)
        assert expanded.system_prompt.count(PERSON) == 1
        assert (fid, PERSON, True) in expanded.shown_facts
        assert await events(engine) == rows

    async def test_shadow_does_not_wait_or_reuse_the_turn_session(self, engine, monkeypatch):
        release = asyncio.Event()
        search = engine._heart.search_facts
        probes = []

        async def slow_search(*args, **kwargs):
            if kwargs.get("track_access") is False:
                probes.append(kwargs)
                await release.wait()
            return await search(*args, **kwargs)

        monkeypatch.setattr(engine._heart, "search_facts", slow_search)
        async with engine._heart.db.session() as session:
            await asyncio.wait_for(turn(engine, session=session), timeout=5)
        release.set()
        assert len(await events(engine)) == 1
        assert len(probes) == 2 and all(p.get("session") is None for p in probes)

    async def test_only_new_regular_facts_are_counted_without_bumping_access(self, engine):
        ids = [
            await add(engine, f"Climbing locker {i} holds a pair of replacement boots.", category="technical", rank=i)
            for i in range(8)
        ]
        original = await turn(engine, background=True)
        actual = {fid for fid, _, _ in original.shown_facts}
        assert 0 < len(actual) < 8
        (data,) = await events(engine)
        assert data["turn_kind"] == "background"
        assert set(data["added"]["facts"]) == set(ids) - actual
        assert data["count"] == 8 - len(actual)
        await asyncio.gather(*_TRACK_ACCESS_TASKS)
        async with engine._heart.db.session() as s:
            for fid in set(ids) - actual:
                assert (await s.get(Fact, fid)).recall_count == 0
        mode(engine, "on")
        assert {fid for fid, _, _ in (await turn(engine)).shown_facts} == set(ids)

    async def test_greeting_and_memory_free_turn_do_not_search(self, engine, monkeypatch):
        await add(engine)
        calls = []

        async def unexpected(*args, **kwargs):
            calls.append(args)
            return []

        monkeypatch.setattr(engine._heart, "search_facts", unexpected)
        for value in ("on", "shadow"):
            mode(engine, value)
            assert PERSON not in (await turn(engine, "hello")).system_prompt
            assert PERSON not in (await turn(engine, without_memory=True)).system_prompt
        assert not await events(engine) and not calls

    async def test_on_shows_five_complete_lines_and_respects_both_disables(self, engine):
        mode(engine, "on")
        facts = [PERSON + " long note" * 28 + f" final word {i}" for i in range(6)]
        for i, content in enumerate(facts):
            await add(engine, content, rank=i)
        result = await turn(engine)
        assert len(result.shown_facts) == 5
        assert all(complete and body in facts for _, body, complete in result.shown_facts)
        engine._settings.profile_intent_leg_budget = 0
        assert not (await turn(engine)).shown_facts
        engine._settings.profile_intent_leg_budget = 100
        engine._settings.profile_intent_leg_enabled = False
        assert not (await turn(engine)).shown_facts

    async def test_core_profile_does_not_repeat(self, engine):
        mode(engine, "on")
        engine._settings.context_budget_overrides["user_profile"] = 400
        await add(engine, CORE, core=True)
        await add(engine, rank=1)
        result = await turn(engine)
        assert result.system_prompt.count(CORE) == result.system_prompt.count(PERSON) == 1
        assert CORE in next(s.content for s in result.sections if s.label == "User Profile")
        assert CORE not in next(s.content for s in result.sections if s.label == "Session Profile")

    async def test_switching_off_discards_a_pending_comparison(self, engine):
        started = asyncio.Event()
        release = asyncio.Event()

        async def pending():
            started.set()
            await release.wait()
            return {}

        await engine._heart.watch_more_facts(pending)
        await asyncio.wait_for(started.wait(), timeout=2)
        mode(engine, "off")
        release.set()
        assert not await events(engine)

    async def test_queue_is_bounded_and_close_drains_checks(self, engine):
        heart = engine._heart
        started = []

        async def block():
            started.append(True)
            await asyncio.Event().wait()

        for _ in range(25):
            await heart.watch_more_facts(block)
        await asyncio.sleep(0)
        assert len(started) == 2 and heart.more_facts_dropped == 3
        checks = list(heart._more_facts_tasks)
        assert len(checks) == 22
        await heart.close()
        assert all(check.cancelled() for check in checks)
        assert not heart._more_facts_tasks
