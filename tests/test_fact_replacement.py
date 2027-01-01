"""New facts can replace differently worded current claims after the save commits."""

import asyncio
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text, update

from nous.api.preamble import CLAUDE_CODE_PREAMBLE
from nous.config import Settings
from nous.heart import replacement
from nous.heart.facts import FactManager
from nous.heart.heart import Heart
from nous.heart.schemas import FactInput
from nous.storage.models import Event, Fact, GraphEdge

REPLACE = ["current", "replaced", 0.8]
NEW = "The regular class moved to Thursday evenings."
OLD = "The regular class takes place on Mondays."


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "bad",
        [],
        {},
        ["current", "gone", 1],
        ["novel", "replaced", 1],
        *[["current", "replaced", value] for value in [True, "1", -0.1, 1.01, float("nan"), float("inf")]],
    ],
)
def test_one_bad_decision_discards_even_the_valid_part_of_the_batch(bad):
    assert replacement.decisions(json.dumps([REPLACE, bad]), 2) == []


def test_require_an_exact_count_and_a_single_current_claim():
    for bad in ("", "null", "{}", "[]", json.dumps([REPLACE, REPLACE])):
        assert not replacement.decisions(bad, 1)
    rows = [REPLACE, ["current", "replaced", 0.799], ["current", "partly", 0.99], ["current", "still_true", 1]]
    rows += [[scope, "replaced", 0.99] for scope in ("mixed", "history", "unsure")]
    decisions = replacement.decisions(json.dumps(rows), len(rows))
    assert [d.replaces for d in decisions] == [True] + [False] * 6


def vector(cosine):
    return [cosine, (1 - cosine**2) ** 0.5] + [0.0] * 1534


class Classifier:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.inputs = []
        self.text = None

    async def call(self, payload, **kwargs):
        assert [block["text"] for block in payload["system"]] == [CLAUDE_CODE_PREAMBLE, replacement.PROMPT]
        data = json.loads(payload["messages"][0]["content"][0]["text"])
        self.inputs.append((payload["model"], data))
        self.started.set()
        await self.release.wait()
        text = self.text if self.text is not None else json.dumps([REPLACE] * len(data["candidates"]))
        return SimpleNamespace(model="actual-model", content=[{"type": "text", "text": text}])


@pytest.fixture
async def manager(db):
    settings = Settings(NOUS_BACKGROUND_MODEL="batch-model", contradiction_model="pair-model")
    fm = FactManager(db, None, "replacement-" + uuid4().hex[:12], settings=settings)
    fm.set_llm_client(Classifier(), settings.contradiction_model)
    try:
        yield fm
    finally:
        fm._llm.release.set()
        await finish(fm)
        async with db.session() as s:
            for table in (GraphEdge, Event, Fact):
                await s.execute(delete(table).where(table.agent_id == fm.agent_id))
            await s.commit()


async def seed(fm, score=0.65, content=OLD, **fields):
    async with fm.db.session() as s:
        row = Fact(agent_id=fm.agent_id, content=content, embedding=vector(score), **fields)
        s.add(row)
        await s.commit()
        return row.id


async def learn(fm, *, source="episode_summarizer", event_date=None, **kwargs):
    return await fm.learn(
        FactInput(content=NEW, subject="Updated class", source=source, event_date=event_date),
        precomputed_embedding=vector(1.0),
        **kwargs,
    )


async def finish(fm):
    await asyncio.gather(*fm._replacement_tasks)


async def state(fm, old):
    async with fm.db.session() as s:
        fact = await s.get(Fact, old)
        events = await s.scalars(
            select(Event.data).where(Event.agent_id == fm.agent_id, Event.event_type == "fact_replacement")
        )
        return fact, events.all()


async def snapshot(fm, fid):
    async with fm.db.session() as session:
        row = await session.scalar(text("SELECT to_jsonb(f) FROM heart.facts f WHERE id=:id"), {"id": fid})
        edges = (
            await session.execute(
                select(GraphEdge.__table__)
                .where((GraphEdge.source_id == fid) | (GraphEdge.target_id == fid))
                .order_by(GraphEdge.id)
            )
        ).all()
        return row, edges


@pytest.mark.postgres_only
class TestReplacement:
    async def test_default_shadow_returns_before_call_finishes_and_cannot_promote(self, manager):
        fm = manager
        assert fm._settings.fact_replacement_mode == "shadow"
        old = await seed(fm, subject="Weekly classes")
        related = await seed(fm, 0.1, "A record with an existing connection to the class.")
        async with fm.db.session() as s:
            s.add(
                GraphEdge(
                    agent_id=fm.agent_id,
                    source_id=related,
                    target_id=old,
                    source_type="fact",
                    target_type="fact",
                    relation="related_to",
                )
            )
            await s.commit()
        before = await snapshot(fm, old)
        assert before[0] and len(before[1]) == 1
        fm._llm.release.clear()
        new = await asyncio.wait_for(learn(fm), timeout=5)
        await asyncio.wait_for(fm._llm.started.wait(), timeout=2)
        assert not new.contradiction_warning
        async with fm.db.session() as s:
            assert (await s.get(Fact, new.id)).active
        fm._settings.fact_replacement_mode = "on"
        fm._llm.release.set()
        await finish(fm)
        assert fm._llm.inputs[0][0] == "batch-model"
        old_row, events = await state(fm, old)
        assert old_row.active and old_row.confidence == 1 and old_row.superseded_by is None
        assert await snapshot(fm, old) == before
        assert events == [
            dict(
                old_id=str(old),
                new_id=str(new.id),
                model="actual-model",
                mode="shadow",
                verdict="replaced",
                scope="current",
                confidence=0.8,
                action="would_replace",
            )
        ]

    async def test_on_only_applies_current_and_logs_every_pair(self, manager):
        fm = manager
        fm._settings.fact_replacement_mode = "on"
        ids = [await seed(fm, 0.74 - i * 0.02, f"Activity {i} was held every Monday.") for i in range(9)]
        fm._llm.text = json.dumps(
            [REPLACE, ["history", "still_true", 0.99], ["mixed", "partly", 0.96]] + [["current", "replaced", 0.79]] * 5
        )
        new = await learn(fm)
        await finish(fm)
        assert len(fm._llm.inputs) == 1
        assert len(fm._llm.inputs[0][1]["candidates"]) == 8
        old, events = await state(fm, ids[0])
        assert not old.active and old.superseded_by == new.id and old.deactivation_reason == "superseded"
        assert len(events) == 8
        assert {e["old_id"]: e["action"] for e in events} == {
            str(fid): "kept" if i else "superseded" for i, fid in enumerate(ids[:8])
        }
        async with fm.db.session() as s:
            assert await s.scalar(
                select(GraphEdge.id).where(
                    GraphEdge.source_id == new.id, GraphEdge.target_id == old.id, GraphEdge.relation == "supersedes"
                )
            )
            for fid in ids[1:]:
                row = await s.get(Fact, fid)
                assert row.active and row.confidence == 1 and row.contradiction_of is None

    @pytest.mark.parametrize("change", ["old", "new", "source", "date", "retired", "shadow", "off"])
    async def test_recheck_both_rows_and_live_mode_after_judgment(self, manager, change):
        fm = manager
        fm._settings.fact_replacement_mode = "on"
        old = await seed(fm)
        fm._llm.release.clear()
        new = await learn(fm)
        await asyncio.wait_for(fm._llm.started.wait(), timeout=2)
        if change in ("off", "shadow"):
            fm._settings.fact_replacement_mode = change
        else:
            changes = {
                "source": {"source": "outside_report"},
                "date": {"event_date": date(2025, 1, 1)},
                "retired": {"active": False},
            }
            async with fm.db.session() as s:
                await s.execute(
                    update(Fact)
                    .where(Fact.id == (new.id if change in ("new", "retired") else old))
                    .values(**changes.get(change, {"content": "Edited after the comparison started."}))
                )
                await s.commit()
        fm._llm.release.set()
        await finish(fm)
        row, events = await state(fm, old)
        assert row.active and row.superseded_by is None
        if change not in ("off", "shadow"):
            assert events[0]["action"] == "skipped"

    @pytest.mark.parametrize(
        "skip",
        ["off", "caller", "disabled", "budget", "outside_report", "cluster_consolidation", "contradiction_resolution"],
    )
    async def test_no_call_on_excluded_saves(self, manager, skip):
        fm = manager
        old = await seed(fm)
        if skip == "budget":
            fm._settings.supersession_classifier_max_per_hour = 1
            assert fm._replacement_budget_ok()
        if skip == "off":
            fm._settings.fact_replacement_mode = "off"
        if skip == "caller":
            async with fm.db.session() as s:
                await learn(fm, session=s)
                await s.commit()
        else:
            await learn(fm, source=skip, check_contradictions=skip != "disabled")
        await finish(fm)
        row, events = await state(fm, old)
        assert not fm._llm.inputs and not events and row.active

    async def test_lower_range_skips_history_but_keeps_undated_and_open_ended_claims(self, manager):
        fm = manager
        fm._settings.temporal_exact_day_dates_enabled = False
        fm._classify_fact_pair = AsyncMock(return_value={"relation": "UNRELATED", "confidence": 0.97})
        day = date(2025, 1, 1)
        await seed(fm, 0.89, "The earlier high similarity observation.", event_date=day)
        await seed(fm, 0.76, "The class meets at nine.", event_date=day)
        await seed(fm, 0.72, "The class meets at ten.", valid_to=day)
        await seed(fm, 0.68, "The class meets at eleven.", valid_from=day)
        await seed(fm, 0.62, OLD)

        await learn(fm)
        await finish(fm)

        fm._classify_fact_pair.assert_awaited_once_with("The earlier high similarity observation.", NEW)
        assert len(fm._llm.inputs) == 1
        assert [r["content"] for r in fm._llm.inputs[0][1]["candidates"]] == ["The class meets at eleven.", OLD]

    async def test_exclusions_dates_lower_bound_and_existing_high_band(self, manager):
        fm = manager
        fm._classify_fact_pair = AsyncMock(return_value={"relation": "UNRELATED", "confidence": 0.97})
        for src in ("outside_report", "cluster_consolidation", "contradiction_resolution", "exemplar_extractor"):
            await seed(fm, 0.74, source=src)
        await seed(fm, 0.72, event_date=date(2025, 1, 1))
        await seed(fm, 0.49)
        await seed(fm, 0.89, "A similar fact that has its own disposition.")
        excluded = await seed(fm, 0.68)
        kept = await seed(fm, 0.51)
        new = await learn(fm, event_date=date(2025, 1, 2), exclude_ids=[excluded])
        await finish(fm)
        fm._classify_fact_pair.assert_awaited_once()
        row, events = await state(fm, kept)
        assert row.active and new.contradiction_warning is None
        assert [e["old_id"] for e in events] == [str(kept)]

    @pytest.mark.parametrize("failure", ["malformed", "timeout", "event"])
    async def test_failure_leaves_the_save_and_the_old_fact_intact(self, manager, monkeypatch, failure):
        fm = manager
        fm._settings.fact_replacement_mode = "on"
        old = await seed(fm)
        if failure == "malformed":
            fm._llm.text = "[]"
        elif failure == "timeout":
            monkeypatch.setattr("nous.heart.facts._REPLACEMENT_TIMEOUT", 0.02)
            fm._llm.release.clear()
        else:
            emit = fm._emit_event

            async def fail(session, event_type, data):
                if event_type == "fact_replacement":
                    raise RuntimeError("event write failed")
                await emit(session, event_type, data)

            monkeypatch.setattr(fm, "_emit_event", fail)
        new = await learn(fm)
        await asyncio.wait_for(finish(fm), timeout=2)
        row, events = await state(fm, old)
        assert fm._llm.inputs and row.active and not events
        assert (await state(fm, new.id))[0].active

    @pytest.mark.parametrize("keyed", [False, True])
    async def test_never_overrules_an_existing_pair_judgment(self, manager, keyed):
        fm = manager
        fm._settings.fact_replacement_mode = "on"
        fm._settings.supersession_key_resolution_enabled = keyed
        fm._classify_fact_pair = AsyncMock(return_value={"relation": "UNRELATED", "confidence": 0.97})
        slot = {"subject_key": "class", "attribute_key": "day"} if keyed else {"subject": "Class time"}
        old = await seed(fm, 0.66 if keyed else 0.82, **slot)
        await fm.learn(FactInput(content=NEW, **slot), precomputed_embedding=vector(1.0))
        await finish(fm)
        fm._classify_fact_pair.assert_awaited_once()
        row, events = await state(fm, old)
        assert row.active and not events and not fm._llm.inputs

    async def test_one_budget_slot_per_batch_even_after_a_bad_reply(self, manager):
        fm = manager
        fm._settings.supersession_classifier_max_per_hour = 1
        await seed(fm)
        await seed(fm, 0.57, "A second class is held weekly on Saturdays.")
        fm._llm.text = "[]"
        await learn(fm)
        await finish(fm)
        assert len(fm._llm.inputs[0][1]["candidates"]) == 2
        assert not fm._replacement_budget_ok()
        assert fm._key_budget_ok()
        assert fm.key_budget_exhausted()

    async def test_duplicate_confirmation_is_not_a_new_save(self, manager):
        fm = manager
        await seed(fm)
        duplicate = await seed(fm, 1.0, NEW)
        new = await learn(fm)
        await finish(fm)
        assert new.id == duplicate and not fm._llm.inputs

    async def test_a_downgrade_before_commit_rolls_back_the_retirement(self, manager, monkeypatch):
        fm = manager
        fm._settings.fact_replacement_mode = "on"
        old = await seed(fm)
        original = fm.apply_supersession
        switched = []

        async def downgrade(*args, **kwargs):
            applied = await original(*args, **kwargs)
            switched.append(applied)
            fm._settings.fact_replacement_mode = "shadow"
            return applied

        monkeypatch.setattr(fm, "apply_supersession", downgrade)
        await learn(fm)
        await finish(fm)
        row, events = await state(fm, old)
        assert switched == [True] and row.active and not events

    async def test_an_earlier_statement_saved_later_cannot_retire_the_current_one(self, manager):
        from datetime import UTC, datetime

        fm = manager
        fm._settings.temporal_supersession_enabled = True
        old = await seed(fm, mentioned_at=datetime(2025, 2, 1, tzinfo=UTC))
        await fm.learn(
            FactInput(content=NEW, mentioned_at=datetime(2025, 1, 1, tzinfo=UTC)), precomputed_embedding=vector(1.0)
        )
        await finish(fm)
        row, events = await state(fm, old)
        assert row.active and not events and not fm._llm.inputs

    async def test_a_burst_bounds_both_phases_and_skips_only_excess_checks(self, manager, caplog, monkeypatch):
        fm = manager
        old = await seed(fm, 1.0)
        fm._llm.release.clear()
        emit = fm._emit_event
        writing = 0
        both_writing = asyncio.Event()
        release_db = asyncio.Event()

        async def hold_write(session, event_type, data):
            nonlocal writing
            if event_type == "fact_replacement":
                writing += 1
                if writing == 2:
                    both_writing.set()
                await release_db.wait()
            await emit(session, event_type, data)

        monkeypatch.setattr(fm, "_emit_event", hold_write)
        caplog.set_level("INFO", logger="nous.heart.facts")
        saved = []
        try:
            # Similar to the old row, dissimilar to each other. All saves return with the model blocked.
            for i in range(23):
                embedding = vector(0.65)
                embedding[1], embedding[i + 1] = embedding[i + 1], embedding[1]
                item = FactInput(content=f"Private schedule number {i} now begins on Thursday.")
                saved.append((await fm.learn(item, precomputed_embedding=embedding)).id)
            assert len(fm._replacement_tasks) == 20
            assert len(fm._llm.inputs) == 2
            skips = [msg for msg in caplog.messages if "queue is full" in msg]
            assert len(skips) == 3 and all("Private schedule" not in msg and OLD not in msg for msg in skips)
            fm._llm.release.set()
            await asyncio.wait_for(both_writing.wait(), timeout=2)
            assert len(fm._llm.inputs) == 2
        finally:
            release_db.set()
            fm._llm.release.set()
        await finish(fm)
        assert len(fm._llm.inputs) == 20 and not fm._replacement_tasks
        row, events = await state(fm, old)
        assert row.active and len(events) == 20
        async with fm.db.session() as s:
            active = await s.scalars(select(Fact.id).where(Fact.agent_id == fm.agent_id, Fact.active.is_(True)))
            assert set(active) == {old, *saved} and len(set(saved)) == 23

    async def test_heart_close_cancels_and_awaits_an_open_check(self, manager):
        fm = manager
        heart = Heart(fm.db, fm._settings, owns_embeddings=False)
        heart.facts = fm
        fm._llm.release.clear()
        old = await seed(fm)
        new = await learn(fm)
        await asyncio.wait_for(fm._llm.started.wait(), timeout=2)
        tasks = list(fm._replacement_tasks)
        assert len(tasks) == 1
        await asyncio.wait_for(heart.close(), timeout=2)
        assert tasks[0].cancelled() and not fm._replacement_tasks
        assert (await state(fm, new.id))[0].active
        row, events = await state(fm, old)
        assert row.active and not events

    async def test_db_timeout_after_supersession_rolls_back(self, manager, monkeypatch):
        fm = manager
        fm._settings.fact_replacement_mode = "on"
        monkeypatch.setattr("nous.heart.facts._REPLACEMENT_DB_TIMEOUT", 0.5)
        old = await seed(fm)
        before = await snapshot(fm, old)
        wrote = []
        original = fm.apply_supersession

        async def block_after_write(*args, **kwargs):
            wrote.append(await original(*args, **kwargs))
            await asyncio.Event().wait()

        monkeypatch.setattr(fm, "apply_supersession", block_after_write)
        new = await learn(fm)
        await asyncio.wait_for(finish(fm), timeout=3)
        assert wrote == [True] and await snapshot(fm, old) == before
        row, events = await state(fm, new.id)
        assert row.active and not events

    async def test_full_key_counter_does_not_stop_replacement_checks(self, manager):
        fm = manager
        fm._settings.supersession_classifier_max_per_hour = 1
        assert fm._key_budget_ok() and fm.key_budget_exhausted()
        old = await seed(fm)
        await learn(fm)
        await finish(fm)
        assert len(fm._llm.inputs) == 1
        assert (await state(fm, old))[1][0]["action"] == "would_replace"

    async def test_full_replacement_counter_does_not_stop_subject_checks(self, manager):
        fm = manager
        fm._settings.supersession_classifier_max_per_hour = 1
        assert fm._replacement_budget_ok() and not fm._replacement_budget_ok()
        fm._classify_fact_pair = AsyncMock(
            return_value={"relation": "UPDATE", "current_fact": "new", "confidence": 0.98}
        )
        old = await seed(fm, 0.82, subject="Updated class")
        new = await learn(fm)
        await finish(fm)
        fm._classify_fact_pair.assert_awaited_once()
        row, events = await state(fm, old)
        assert row.superseded_by == new.id and not events

    async def test_more_similar_other_agent_never_reaches_the_model(self, manager):
        fm = manager
        other = "foreign-" + uuid4().hex[:12]
        async with fm.db.session() as s:
            for score in (0.999, 0.84):
                s.add(Fact(agent_id=other, content="Foreign schedule data", embedding=vector(score)))
            await s.commit()
        try:
            old = await seed(fm, 0.62)
            await learn(fm)
            await finish(fm)
            candidates = fm._llm.inputs[0][1]["candidates"]
            assert [r["content"] for r in candidates] == [OLD]
            assert [e["old_id"] for e in (await state(fm, old))[1]] == [str(old)]
        finally:
            async with fm.db.session() as s:
                await s.execute(delete(Fact).where(Fact.agent_id == other))
                await s.commit()
