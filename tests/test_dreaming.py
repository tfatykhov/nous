"""Synthetic notes and a scripted provider, with real PostgreSQL vectors and transactions."""

import asyncio
import json
import re
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from test_more_facts import add, engine, turn  # noqa: F401

from nous.api.preamble import CLAUDE_CODE_PREAMBLE
from nous.autonomy.store import AutonomyStore
from nous.heart.dreaming import NIGHT, PICK, PICKER, Dreaming
from nous.storage.models import Event, Fact

pytestmark = pytest.mark.postgres_only
HIDDEN = "An imagined situation, withheld from chat."
TODAY = date(2026, 1, 1)


class Model:
    supports_call_context = True

    def __init__(self):
        self.calls = []
        self.available = True
        self.result = {"dreams": []}
        self.wait = None

    def dream_available(self, model):
        return self.available

    async def call(self, payload, call_context):
        assert payload["system"][0] == {"type": "text", "text": CLAUDE_CODE_PREAMBLE}
        effort = "low" if call_context.purpose == "wide_picker" else "medium"
        assert call_context.effort == effort and call_context.single_attempt
        assert payload["output_config"]["effort"] == effort and "tools" not in payload
        prompt = payload["messages"][0]["content"]
        self.calls.append((payload["model"], prompt))
        if self.wait:
            await self.wait()
        data = self.result(prompt) if callable(self.result) else self.result
        return SimpleNamespace(content=[{"type": "text", "text": json.dumps(data)}])


@pytest.fixture
async def service(engine):  # noqa: F811
    cfg = engine._settings
    assert cfg.dreaming_mode == "off"
    AutonomyStore(None, cfg)._set("more_facts_mode", "off")
    d = Dreaming(engine._heart.db, cfg, engine._brain.embeddings, Model())
    engine._heart.dreaming = d
    try:
        yield d
    finally:
        await d.close()
        await sql(d, "DELETE FROM heart.dream_batches WHERE agent_id=:agent")


def enable(d, mode="shadow", calls=60):
    store = AutonomyStore(None, d.settings)
    store._set("dreaming_mode", mode)
    store._set("dream_max_calls_per_day", calls)


async def sql(d, stmt):
    async with d.db.session() as session:
        result = await session.execute(text(stmt), {"agent": d.agent})
        await session.commit()
        return result


async def events(d, event_type="dream_facts"):
    while d._tasks:
        await asyncio.gather(*tuple(d._tasks), return_exceptions=True)
    async with d.db.session() as s:
        return list(
            await s.scalars(
                select(Event.data)
                .where(Event.agent_id == d.agent, Event.event_type == event_type)
                .order_by(Event.created_at)
            )
        )


async def populate(d, n):
    vector = await d.embeddings.embed("query")
    now = datetime.now(UTC)
    rows = []
    for i in range(n):
        v = vector.copy()
        v[0] += 0.01 * i
        rows.append(
            Fact(
                id=uuid4(),
                agent_id=d.agent,
                category="person",
                content=f"Note {i}",
                embedding=v,
                learned_at=now - timedelta(minutes=i),
            )
        )
    async with d.db.session() as s:
        s.add_all(rows)
        await s.commit()
        return [r.id for r in rows]


async def test_night_reserves_once_per_batch_maps_numbers_and_interrupts(service):
    d = service
    ids = await populate(d, 11)
    assert (await d.sleep())["outcome"] == "off"
    enable(d)
    d.client.available = False
    assert (await d.sleep())["outcome"] == "unavailable"
    assert not d.client.calls and not (await sql(d, "SELECT id FROM heart.dream_batches WHERE agent_id=:agent")).all()
    d.client.available = True

    async def wake():
        d.chat_count += 1

    d.client.wait = wake
    d.client.result = {
        "dreams": [{"note": 1, "situation": HIDDEN, "also": [9, 0, 2, 999, 1, 2, 3, 4]}] * 4
        + [{"note": 99, "situation": "bad number", "also": []}]
    }
    assert await d.sleep() == {"outcome": "interrupted", "calls": 1, "failed": 0}
    [(model, prompt)] = d.client.calls
    assert model == d.settings.dream_model and prompt.startswith(NIGHT)
    assert str(ids[0]) not in prompt and "8. Note 7 (" in prompt
    assert "Other notes:\n9. Note 10 (" in prompt and "11. Note 8 (" in prompt
    rows = (await sql(d, "SELECT * FROM heart.fact_dreams WHERE agent_id=:agent")).all()
    assert len(rows) == 10 and sum(bool(row.situation) for row in rows) == 3
    for row in rows:
        if row.situation:
            assert row.fact_id == ids[0] and row.also == [ids[10], ids[1], ids[2]]
            assert row.situation == HIDDEN and row.embedding is not None
    assert (await sql(d, "SELECT count(*) FROM heart.facts WHERE agent_id=:agent")).scalar() == 11


async def test_failed_nights_restart_and_rolling_limit(service):
    d = service
    await populate(d, 1)
    enable(d, calls=1)
    d.client.result = {"dreams": [{"note": True, "situation": "bad", "also": []}]}
    for _ in range(3):
        assert (await d.sleep())["failed"] == 1
        other = Dreaming(d.db, d.settings, d.embeddings, d.client)
        assert (await other.sleep())["calls"] == 0
        await sql(d, "UPDATE heart.dream_batches SET started_at=started_at-interval '25 hours' WHERE agent_id=:agent")
    assert (await d.sleep())["calls"] == 0
    assert len(d.client.calls) == 3
    assert not (await sql(d, "SELECT id FROM heart.fact_dreams WHERE agent_id=:agent")).all()


async def test_picker_uses_twenty_plus_twenty_whole_notes_and_refreshes(service):
    d = service
    ids = await populate(d, 65)
    enable(d)
    await d._finish(uuid4(), "model", [(i, 0, HIDDEN, []) for i in ids[40:60]])
    seen = set()

    def pick(prompt):
        assert prompt.startswith(PICK) and "Today: Thursday, 2026-01-01\nMessage: query\nNotes:" in prompt
        assert HIDDEN not in prompt
        numbers = {int(i): int(n) for n, i in re.findall(r"(\d+)\. Note (\d+) \(", prompt)}
        seen.update(numbers)
        return {"notes": [0, 99, numbers[40], *(numbers[i] for i in range(9))]}

    d.client.result = pick
    async with d.db.session() as s:
        result = await d.choose(s, d.agent, "query", TODAY, visible={str(ids[0])})
        assert result.candidates == 40 and seen == set(range(20)) | set(range(40, 60))
        assert len(result.facts) == 9 and ids[0] not in result.origins and result.origins[ids[40]]
        assert d.client.calls[0][0] == PICKER
        result = await d.choose(s, d.agent, "query", TODAY, render=lambda note: note.content.ljust(1600))
        assert len(result.lines) == 1 and len(result.lines[0]) == 1600
        assert all(not f.recall_count for f in await s.scalars(select(Fact).where(Fact.agent_id == d.agent)))
    await sql(d, "UPDATE heart.fact_dreams SET generation=1 WHERE agent_id=:agent")
    d.client.result = {"notes": []}
    async with d.db.session() as s:
        result = await d.choose(s, d.agent, "query", TODAY)
        assert result.candidates == 40 and "Note 40 (" not in d.client.calls[-1][1]
    enable(d, calls=0)
    await d.sleep()
    assert (await sql(d, "SELECT distinct generation FROM heart.fact_dreams WHERE agent_id=:agent")).scalar_one() == 0


async def test_chat_modes_and_no_hidden_text(engine, service, monkeypatch):  # noqa: F811
    from nous.observability.retrieval_logger import RetrievalLogger

    log = RetrievalLogger(candidate_sample_rate=1.0)
    monkeypatch.setattr("nous.cognitive.context.get_active_retrieval_logger", lambda: log)
    d = service
    note = "The workshop has a step at the door."
    fid = await add(engine, note)
    d.client.result = {"notes": [1]}
    off = await turn(engine)
    assert note not in off.system_prompt and not d.client.calls
    enable(d)
    await turn(engine, background=True)
    await turn(engine, without_memory=True)
    await turn(engine, query="hi")
    assert not await events(d)
    blocker = asyncio.Event()
    d.client.wait = blocker.wait
    before = await turn(engine, turn_number=5)
    assert before.shown_facts == off.shown_facts and note not in before.system_prompt
    blocker.set()
    [data] = await events(d)
    assert data["retrieval_id"] == before.retrieval_trace.id
    assert data["mode"] == "shadow" and data["outcome"] == "ok"
    assert data["turn_number"] == 5 and data["added"][0]["fact_id"] == fid
    assert note not in json.dumps(data) and not data["more_facts"]
    enable(d, "on")
    live = await turn(engine, turn_number=6)
    assert live.system_prompt.count(note) == 1 and HIDDEN not in live.system_prompt
    assert note in live.sections_by_tier["dynamic"]
    assert any(i == fid for i, _, _ in live.shown_facts)
    assert (await events(d))[-1]["added"] == data["added"]


async def test_timeout_failure_and_drop(service):
    d = service
    await populate(d, 1)
    enable(d, "on")
    args = dict(message="query", query=None, visible=set(), render=None, session_id="s", turn_number=1, entry_id="x")
    d.client.result = {"notes": "bad"}
    assert not (await d.day(**args)).facts
    cleanup = asyncio.Event()

    async def slow():
        try:
            await asyncio.Event().wait()
        finally:
            await cleanup.wait()

    d.client.wait = slow
    try:
        assert not (await asyncio.wait_for(d.day(**args), 4)).facts
    finally:
        cleanup.set()
    enable(d)
    await d.day(**args)
    enable(d, "off")
    rows = await events(d)
    assert sorted(r["outcome"] for r in rows) == ["dropped", "failed", "timeout"]
    assert all(not r["added"] and r["picker_answers"] == 0 for r in rows)


@pytest.mark.parametrize("other", ["ok", "invalid", "error", "slow"])
async def test_picker_pair(service, other):
    d = service
    enable(d, "on")
    ids = await populate(d, 12)
    started = asyncio.Event()
    orders = []
    active = set()

    async def call(payload, call_context):
        assert call_context.single_attempt and payload["max_tokens"] == 512
        prompt = payload["messages"][0]["content"]
        order = [int(i) for i in re.findall(r"\d+\. Note (\d+) \(", prompt)]
        n = len(orders)
        orders.append(order)
        active.add(n)
        try:
            if n == 0:
                await started.wait()  # Requires concurrent requests even when B fails.
                if other == "error":
                    raise RuntimeError("provider failure")
                picks = [0, 2, 2, 4, 6, 8, 10]
            else:
                started.set()
                if other == "slow":
                    await asyncio.Event().wait()
                if other == "invalid":
                    return SimpleNamespace(content=[dict(type="text", text="{")])
                picks = [1, 3, 4, 5, 7, 9, 11]
            answer = {"notes": [order.index(i) + 1 for i in picks]}
            return SimpleNamespace(content=[dict(type="text", text=json.dumps(answer))])
        finally:
            active.remove(n)

    d.client.call = call
    result = await d.day(
        message="query", query=None, visible=set(), render=None, session_id="s", turn_number=1, entry_id="entry"
    )
    assert not active and len(orders) == 2 and orders[0] != orders[1]
    assert sorted(orders[0]) == sorted(orders[1]) == list(range(12))
    expected = [0, 2, 4, 6, 8, 10]
    if other == "ok":
        expected = list(range(10))
    elif other == "error":
        expected = [1, 3, 4, 5, 7, 9, 11]
    assert [f.id for f in result.facts] == [ids[i] for i in expected]
    [data] = await events(d)
    assert data["outcome"] == "ok" and data["picker_answers"] == (2 if other == "ok" else 1)
    if other == "slow":
        assert data["picker_ms"] < 1000 and 2500 < data["elapsed_ms"] <= 3000


@pytest.mark.parametrize(
    "visible,expected",
    [
        ([], [0, 10, 1, 11, 2, 12, 3, 13, 4, 14]),
        ([0, 1, 10, 11], [2, 12, 3, 13, 4, 14, 5, 15, 6, 16]),
        # A's eleventh and twelfth picks never get a place, even if space remains.
        ([*range(9), 10, 11], [12, 13, 14, 15, 16, 17, 18, 9, 19]),
    ],
)
async def test_each_answer_is_capped_then_visible_notes_leave_room(service, visible, expected):
    d = service
    enable(d, "on")
    ids = await populate(d, 22)
    answers = iter([[*range(10), 20, 21], range(10, 20)])

    def reply(prompt):
        numbers = {int(i): int(n) for n, i in re.findall(r"(\d+)\. Note (\d+) \(", prompt)}
        return {"notes": [numbers[i] for i in next(answers)]}

    d.client.result = reply
    result = await d.day(
        message="query",
        query=None,
        visible={str(ids[i]) for i in visible},
        render=None,
        session_id="s",
        turn_number=1,
        entry_id="entry",
    )
    assert [f.id for f in result.facts] == [ids[i] for i in expected]
    [data] = await events(d)
    assert data["picker_answers"] == 2 and len(data["added"]) <= 10
    assert [a["fact_id"] for a in data["added"]] == [str(ids[i]) for i in expected]
    assert data["tokens"] == (len("\n".join(result.lines)) + 3) // 4


async def test_two_try_limit_covers_pairs(service):
    d = service
    enable(d, "shadow")
    await populate(d, 1)
    release = asyncio.Event()
    both = asyncio.Event()

    async def hold():
        if len(d.client.calls) == 4:
            both.set()
        await release.wait()

    d.client.wait = hold
    d.client.result = {"notes": [1]}
    for i in range(3):
        await d.day(
            message="query", query=None, visible=set(), render=None, session_id="s", turn_number=i, entry_id=str(i)
        )
    try:
        await asyncio.wait_for(both.wait(), 2)
        assert len(d.client.calls) == 4
    finally:
        release.set()
    rows = await events(d)
    assert len(rows) == 3 and len(d.client.calls) == 6 and all(r["picker_answers"] == 2 for r in rows)


@pytest.mark.parametrize("wide", [0, 200])
async def test_no_other_agent_retirements_or_situations_in_recall(service, engine, wide):  # noqa: F811
    from nous.api.retrieval_pipeline import run_recall_pipeline
    from nous.storage.models import GraphEdge

    d = service
    enable(d, "on")
    wide_choice(d, "on" if wide else "off")
    primary, retired, stale = await populate(d, 3)
    foreign = uuid4()
    async with d.db.session() as session:
        (await session.get(Fact, retired)).active = False
        session.add(
            Fact(
                id=foreign,
                agent_id="foreign-" + d.agent,
                content="Other household",
                embedding=await d.embeddings.embed("query"),
            )
        )
        await session.commit()
    try:
        await d._finish(uuid4(), "model", [(primary, 0, HIDDEN, [retired, foreign, stale])])

        async def retire_during_picker():
            async with d.db.session() as session:
                (await session.get(Fact, stale)).active = False
                await session.commit()

        d.client.result = {"notes": [1, 2]}
        d.client.wait = retire_during_picker
        async with d.db.session() as s:
            result = await d.choose(s, d.agent, "query", TODAY, wide=wide)
            assert list(result.origins) == [primary]
            with pytest.raises(ValueError):
                await d.choose(s, "foreign-" + d.agent, "query", TODAY)
            hint = (await sql(d, "SELECT id FROM heart.fact_dreams WHERE agent_id=:agent")).scalar_one()
            assert not await s.scalar(
                select(GraphEdge.id).where((GraphEdge.source_id == hint) | (GraphEdge.target_id == hint))
            )
        prompt = d.client.calls[0][1]
        assert all(value not in prompt for value in (HIDDEN, "Note 1", "Other household"))
        found = await engine._heart.search_facts("query")
        assert HIDDEN not in str(found)
        deep, _ = await run_recall_pipeline("query", engine._heart, engine._brain, d.settings)
        assert HIDDEN not in str(deep)
        live = await turn(engine, turn_number=7)
        assert HIDDEN not in live.system_prompt and HIDDEN not in str(await events(d))
        assert all(HIDDEN not in p for _, p in d.client.calls)
    finally:
        async with d.db.session() as session:
            await session.delete(await session.get(Fact, foreign))
            await session.commit()


async def test_real_pre_turn_interrupts_only_for_interactive_chat(service, engine):  # noqa: F811
    from nous.cognitive.layer import CognitiveLayer

    d = service
    enable(d)
    layer = CognitiveLayer(engine._brain, engine._heart, d.settings, identity_prompt="Assistant")
    for kind, count in [("continuation", 0), ("interactive", 1)]:
        await layer.pre_turn(d.agent, uuid4().hex, "hello", context_kind=kind, skip_episode=True, without_memory=True)
        assert d.chat_count == count


async def test_cap_is_shared_across_workers_even_before_reply(service):
    d = service
    enable(d, calls=1)
    await populate(d, 9)
    other = Dreaming(d.db, d.settings, d.embeddings, d.client)
    first, second = await asyncio.gather(d.sleep(), other.sleep())
    assert first["calls"] + second["calls"] == len(d.client.calls) == 1
    assert (await sql(d, "SELECT outcome FROM heart.dream_batches WHERE agent_id=:agent")).scalar_one() == "ok"


@pytest.mark.parametrize("owner,generation", [("different-agent", 0), (None, 1)])
async def test_night_defers_an_embedding_from_another_agent_or_generation(service, monkeypatch, owner, generation):
    from nous.brain.vector_slot import Vector

    d = service
    [fid] = await populate(d, 1)

    async def mismatched(texts):
        return [Vector([1.0] * 1536, owner or d.agent, generation) for _ in texts]

    monkeypatch.setattr(d.embeddings, "embed_batch", mismatched)
    await d._finish(uuid4(), "model", [(fid, 0, HIDDEN, [])])
    row = (await sql(d, "SELECT situation,embedding FROM heart.fact_dreams WHERE agent_id=:agent")).one()
    assert row.situation == HIDDEN and row.embedding is None


async def test_extra_candidates_preserve_the_active_set_and_exclude_other_retirements(service):
    d = service
    ids = await populate(d, 75)
    foreign = uuid4()
    async with d.db.session() as s:
        for i in range(50, 75):
            note = await s.get(Fact, ids[i])
            note.active = False
            note.deactivation_reason = {
                50: "merged",
                51: "superseded",
                52: "removed",
                53: "user",
                54: "rollback",
                55: None,
            }.get(i, "stale")
            if i == 56:
                note.superseded_by = ids[0]
        s.add(
            Fact(
                id=foreign,
                agent_id="other-" + d.agent,
                content="Other household",
                active=False,
                deactivation_reason="stale",
                embedding=await d.embeddings.embed("query"),
            )
        )
        await s.commit()
    try:
        enable(d, "on")
        d.client.result = {"notes": list(range(1, 51))}
        async with d.db.session() as s:
            plain = await d.choose(s, d.agent, "query", TODAY)
            AutonomyStore(None, d.settings)._set("forgotten_notes_mode", "on")
            extra = await d.choose(s, d.agent, "query", TODAY)
        assert (plain.candidates, extra.candidates, len(extra.facts)) == (40, 50, 10)
        old, other_old, new, other_new = [set(map(int, re.findall(r"Note (\d+) \(", p))) for _, p in d.client.calls]
        assert old == other_old == set(range(40))
        assert new == other_new == old | set(range(57, 67))
        assert d.client.calls[2][1] != d.client.calls[3][1]
        prompt = d.client.calls[-1][1]
        assert "Other household" not in prompt and "forgotten" not in prompt.split("\nNotes:\n")[-1]
        assert str(ids[57]) not in prompt and extra.forgotten_ms > 0
    finally:
        async with d.db.session() as s:
            await s.delete(await s.get(Fact, foreign))
            await s.commit()


async def stale_note(d):
    fid = uuid4()
    async with d.db.session() as s:
        s.add(
            Fact(
                id=fid,
                agent_id=d.agent,
                active=False,
                deactivation_reason="stale",
                learned_at=datetime(2024, 1, 2, tzinfo=UTC),
                content="Old note",
                embedding=await d.embeddings.embed("query"),
            )
        )
        await s.commit()
    return fid


@pytest.mark.parametrize("dreaming", ["off", "shadow", "on"])
@pytest.mark.parametrize("forgotten", ["off", "shadow", "on"])
async def test_forgotten_modes(service, engine, dreaming, forgotten):  # noqa: F811
    d = service
    await add(engine, "Current note")
    fid = await stale_note(d)
    enable(d, dreaming)
    AutonomyStore(None, d.settings)._set("forgotten_notes_mode", forgotten)
    d.client.result = {"notes": [1, 2]}

    async def snapshot():
        async with d.db.session() as s:
            row = await s.get(Fact, fid)
            return (
                row.active,
                row.deactivation_reason,
                row.recall_count,
                row.last_recalled_at,
                row.confirmation_count,
                row.last_confirmed,
                row.updated_at,
            )

    before = await snapshot()
    await turn(engine, background=True)
    await turn(engine, without_memory=True)
    assert not await events(d) and not await events(d, "forgotten_facts")
    result = await turn(engine, turn_number=4)
    main, extra = await events(d), await events(d, "forgotten_facts")
    assert before == await snapshot()
    if dreaming == "off":
        assert not d.client.calls and not main and not extra
        return
    assert len(d.client.calls) == (4 if forgotten == "shadow" else 2)
    assert all(e["picker_answers"] == 2 for e in main + extra)
    assert sum("Old note" in p for _, p in d.client.calls) == 2 * int(forgotten != "off")
    assert ("Old note" in result.system_prompt) == (dreaming == forgotten == "on")
    assert ("Current note" in result.system_prompt) == (dreaming == "on")
    assert len(main) == 1 and len(extra) == int(forgotten == "shadow")
    if forgotten != "on":
        assert "picked_forgotten" not in main[0] and str(fid) not in str(main)
    if forgotten == "off":
        return
    data = (extra or main)[0]
    assert data["picked_forgotten"] == [str(fid)] and "Old note" not in json.dumps(data)
    assert data["outcome"] == "ok" and data["forgotten_ms"] > 0 and data["tokens"] > 0
    assert data["turn_number"] == 4 and data["elapsed_ms"] < 3000
    assert data["mode"] == ("shadow" if extra else dreaming)
    assert sorted(a["source"] for a in data["added"]) == (["forgotten"] if extra else ["forgotten", "search"])
    if dreaming == forgotten == "on":
        assert "2024-01-02" in result.system_prompt


async def test_forgotten_watch_does_not_delay_or_change_prompt(service, engine, monkeypatch):  # noqa: F811
    d = service
    now = datetime.now(UTC)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("nous.cognitive.context.datetime", Frozen)
    await add(engine, "Current note")
    await stale_note(d)
    enable(d, "on")
    d.client.result = {"notes": [1]}
    first = await turn(engine)
    await events(d)
    AutonomyStore(None, d.settings)._set("forgotten_notes_mode", "shadow")
    release = asyncio.Event()

    async def block_comparison():
        if "Old note" in d.client.calls[-1][1]:
            await release.wait()

    d.client.wait = block_comparison
    try:
        second = await turn(engine)
        assert first.system_prompt == second.system_prompt and first.shown_facts == second.shown_facts
    finally:
        release.set()
    [comparison] = await events(d, "forgotten_facts")
    assert comparison["outcome"] == "ok"


@pytest.mark.parametrize("reason", ["user", "removed"])
async def test_forgetting_cannot_revive_a_removed_note(service, engine, reason):  # noqa: F811
    d = service
    fid = await stale_note(d)
    d.client.result = {"notes": [1]}

    async def remove():
        await engine._heart.deactivate_fact(fid, reason=reason)

    d.client.wait = remove
    async with d.db.session() as s:
        result = await d.choose(s, d.agent, "query", TODAY, include_forgotten=True)
    assert len(d.client.calls) == 2
    assert not result.facts and not result.forgotten
    async with d.db.session() as s:
        assert (await s.get(Fact, fid)).deactivation_reason == reason
        await d.choose(s, d.agent, "query", TODAY, include_forgotten=True)
    assert len(d.client.calls) == 2


def wide_choice(d, mode="on", size=200):
    store = AutonomyStore(None, d.settings)
    store._set("wide_choice_mode", mode)
    store._set("wide_choice_notes", str(size))


@pytest.mark.parametrize("dreaming", ["off", "shadow", "on"])
@pytest.mark.parametrize("wide", ["off", "shadow", "on"])
async def test_wide_modes(service, engine, dreaming, wide):  # noqa: F811
    d = service
    note = "The workshop has a step at the door."
    await add(engine, note)
    enable(d, dreaming)
    wide_choice(d, wide, 100)
    d.client.result = {"notes": [1]}
    await turn(engine, background=True)
    await turn(engine, without_memory=True)
    assert not d.client.calls and not await events(d, "wide_facts")
    answer = await turn(engine)
    main, shadow = await events(d), await events(d, "wide_facts")
    assert (note in answer.system_prompt) == (dreaming == "on")
    if dreaming == "off":
        assert not d.client.calls and not main and not shadow
        return
    models = [m for m, _ in d.client.calls]
    assert models.count(PICKER) == (0 if wide == "on" else 2)
    assert models.count("claude-sonnet-5-6") == int(wide != "off")
    assert len(shadow) == int(wide == "shadow" or (wide == "on" and dreaming == "shadow"))
    assert len(main) == int(dreaming == "on" or wide != "on")
    for event in main + shadow:
        assert event["outcome"] == "ok" and event["picks"] == event["candidates"] == 1
        assert event["mode"] == ("shadow" if event in shadow else dreaming)
        assert event["picker_ms"] <= event["elapsed_ms"] + 1
        assert event["added"][0]["source"] == "search"
        assert note not in json.dumps(event)
        if event["way"] == "wide":
            assert event["limit"] == 100 and event["picker_answers"] == 1
            assert event["model"] == d.settings.wide_choice_model


async def test_wide_watch_never_delays_or_changes_the_answer(service, engine):  # noqa: F811
    d = service
    await add(engine, "Current note")
    enable(d, "on")
    d.client.result = {"notes": [1]}
    baseline = await turn(engine)
    await events(d)
    wide_choice(d, "shadow")
    original = d.client.call
    release = asyncio.Event()

    async def call(payload, call_context):
        if call_context.purpose == "wide_picker":
            await release.wait()
        return await original(payload, call_context)

    d.client.call = call
    try:
        answer = await asyncio.wait_for(turn(engine), 3)
        assert answer.system_prompt == baseline.system_prompt
    finally:
        release.set()
    [wide] = await events(d, "wide_facts")
    assert wide["outcome"] == "ok"


async def test_wide_unavailable_before_call_only(service):
    d = service
    await populate(d, 1)
    enable(d, "on")
    wide_choice(d)
    args = dict(message="query", query=None, visible=set(), render=None, session_id="s", turn_number=1, entry_id="x")
    d.client.available = False
    d.client.result = {"notes": [1]}
    assert (await d.day(**args)).facts
    [event] = await events(d)
    assert event["unavailable_model"] == d.settings.wide_choice_model and event["way"] == "usual"
    assert [m for m, _ in d.client.calls] == [PICKER, PICKER]
    wide_choice(d, "shadow")
    await d.day(**args, watch_wide=True)
    [skipped] = await events(d, "wide_facts")
    assert skipped["outcome"] == "unavailable" and skipped["way"] == "wide" and len(d.client.calls) == 2
    wide_choice(d)
    d.client.available = True
    d.client.result = {"notes": "bad"}
    assert not (await d.day(**args)).facts
    assert len(d.client.calls) == 3 and (await events(d))[-1]["outcome"] == "failed"


def test_alternating_lists_skip_duplicates_and_fill_from_either_side():
    from nous.heart.dreaming import _alternate

    assert list(_alternate([1, 2, 3, 4, 5], [(7, 5), (8, 2)], 5)) == [1, 5, 2, 3, 4]
    assert _alternate([1], [(7, 1), (8, 2), (8, 3)], 3) == {1: None, 2: 8, 3: 8}
    assert list(_alternate([1, 2], [(7, 3), (8, 4)], 3)) == [1, 3, 2]


async def test_wide_real_lists_and_prefix(service, monkeypatch):
    d = service
    ids = await populate(d, 245)
    enable(d, "on")
    await d._finish(uuid4(), "model", [(ids[240], 0, HIDDEN, [ids[241], ids[242]])])
    monkeypatch.setattr("nous.heart.dreaming.random.shuffle", lambda rows: None)
    d.client.result = {"notes": [2, 4, 6, 6]}
    async with d.db.session() as s:
        for size in [100, 200]:
            result = await d.choose(s, d.agent, "query", TODAY, wide=size)
            assert result.candidates == size
            assert list(result.origins) == ids[240:243]
            assert all(result.origins.values())
    small, large = [re.findall(r"Note (\d+) \(", p) for _, p in d.client.calls]
    assert small == large[:100] and len(set(large)) == 200
    assert large[:6] == ["0", "240", "1", "241", "2", "242"]
    assert HIDDEN not in d.client.calls[0][1]


async def test_wide_stale_search_and_dream_eligibility(service, engine, monkeypatch):  # noqa: F811
    d = service
    ids = await populate(d, 110)
    enable(d, "on")
    wide_choice(d, size=100)
    await d._finish(uuid4(), "model", [(ids[-1], 0, HIDDEN, [ids[-2], *ids[1:3]])])
    await stale_note(d)
    async with d.db.session() as session:
        for fid, reason in zip(
            [*ids[1:6], ids[-1]], ["user", "removed", "merged", "superseded", "stale", "stale"], strict=True
        ):
            row = await session.get(Fact, fid)
            row.active, row.deactivation_reason = False, reason
            if fid == ids[5]:
                row.superseded_by = ids[0]
        await session.commit()
    monkeypatch.setattr("nous.heart.dreaming.random.shuffle", lambda rows: None)
    d.client.result = {"notes": list(range(1, 11))}
    store = AutonomyStore(None, d.settings)
    store._set("forgotten_notes_mode", "shadow")
    await turn(engine)
    assert len(d.client.calls) == 1 and not await events(d, "forgotten_facts")
    assert "Old note" not in d.client.calls[0][1]
    store._set("forgotten_notes_mode", "on")
    async with d.db.session() as s:
        result = await d.choose(s, d.agent, "query", TODAY, wide=100)
    assert result.candidates == 100 and ids[-1] in result.forgotten and ids[-2] in result.origins
    notes = d.client.calls[-1][1].split("\nNotes:\n")[1]
    assert "Old note" in notes and "forgotten" not in notes and HIDDEN not in notes
    assert not set(re.findall(r"Note (\d+) \(", notes)) & {"1", "2", "3", "4", "5"}


@pytest.mark.parametrize("wide", [0, 200])
async def test_picker_transport_and_recheck_on_a_fresh_transaction(service, wide):
    import httpx

    from nous.api.anthropic_client import HttpxAnthropicClient
    from nous.llm.directory import Directory
    from nous.llm.router import Router

    d = service
    ids = await populate(d, 3)
    directory = Directory(d.settings, d.db)
    directory.claude = True
    client = HttpxAnthropicClient(d.settings)
    d.client = Router(directory, client)
    sent = []
    held = []
    async with d.db.session() as s:

        async def reply(request):
            held.append(s.in_transaction())
            sent.append(json.loads(request.content))
            if len(sent) == 1:
                async with d.db.session() as changed:
                    (await changed.get(Fact, ids[0])).content = "Edited"
                    (await changed.get(Fact, ids[1])).active = False
                    await changed.commit()
            return httpx.Response(
                200, json={"content": [{"type": "text", "text": '{"notes":[1,2,3]}'}], "stop_reason": "end_turn"}
            )

        async with httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(reply)) as mock:
            client._http = mock
            result = await d.choose(s, d.agent, "query", TODAY, wide=wide)
    assert list(result.origins) == [ids[2]]
    assert held == ([False] if wide else [False, False])
    for body in sent:
        assert body["system"][0] == {"type": "text", "text": CLAUDE_CODE_PREAMBLE}
        assert body["model"] == ("claude-sonnet-5-6" if wide else PICKER)
        assert body["output_config"] == {"effort": "low" if wide else "medium"}
        assert body["max_tokens"] == (4096 if wide else 512)
        assert body["messages"][0]["content"].startswith(
            PICK + "\n\nToday: Thursday, 2026-01-01\nMessage: query\nNotes:"
        )
        if not wide:
            assert body["thinking"] == {"type": "disabled"}


async def test_wide_deadline_does_not_wait_for_transport_cleanup(service):
    d = service
    await populate(d, 1)
    enable(d, "on")
    wide_choice(d)
    cleanup = asyncio.Event()

    async def wait():
        try:
            await asyncio.Event().wait()
        finally:
            await cleanup.wait()

    d.client.wait = wait
    args = dict(message="query", query=None, visible=set(), render=None, session_id="s", turn_number=1, entry_id="x")
    try:
        assert not (await asyncio.wait_for(d.day(**args), 9)).facts
    finally:
        cleanup.set()
    [event] = await events(d)
    assert event["outcome"] == "timeout" and event["elapsed_ms"] >= 7900
    assert len(d.client.calls) == 1 and event["picks"] == 0 and event["picker_ms"] > 0
