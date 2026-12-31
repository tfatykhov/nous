"""Tests for F027 Supersession Detection.

Covers:
- FactSummary.superseded_by field
- apply_supersession_filter (soft suppression)
- track_access / _fire_track_access
- _classify_fact_pair (LLM classifier)
- _find_contradiction LLM routing
- Sleep handler phases (stale_scan, cluster_consolidation)
- Sleep phase registration
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

import nous.heart.facts as facts_module
from nous.heart.facts import FactManager
from nous.heart.schemas import FactSummary
from nous.storage.models import Fact


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_summary(
    *,
    id: UUID | None = None,
    score: float | None = 1.0,
    superseded_by: UUID | None = None,
    confidence: float = 0.9,
    active: bool = True,
) -> FactSummary:
    return FactSummary(
        id=id or uuid4(),
        content="test fact",
        category="technical",
        subject="test",
        confidence=confidence,
        active=active,
        score=score,
        superseded_by=superseded_by,
    )


def _mock_llm_response(result_dict: dict) -> MagicMock:
    """Create a mock LLM client that returns a tool_use block."""
    response = MagicMock()
    response.content = [
        {"type": "tool_use", "id": "call_1", "name": "classify_facts", "input": result_dict}
    ]
    client = AsyncMock()
    client.call = AsyncMock(return_value=response)
    return client


# ===========================================================================
# TestFactSummarySupersededBy
# ===========================================================================

class TestFactSummarySupersededBy:
    """Test that superseded_by field exists on FactSummary."""

    def test_field_present(self):
        uid = uuid4()
        s = _make_summary(superseded_by=uid)
        assert s.superseded_by == uid

    def test_defaults_none(self):
        s = FactSummary(
            id=uuid4(),
            content="x",
            category="technical",
            subject="x",
            confidence=1.0,
            active=True,
        )
        assert s.superseded_by is None


# ===========================================================================
# TestApplySupersessionFilter
# ===========================================================================

class TestApplySupersessionFilter:
    """Test soft suppression filter on search results."""

    def test_no_superseded_unchanged(self):
        results = [_make_summary(score=0.9), _make_summary(score=0.8)]
        filtered = FactManager.apply_supersession_filter(results)
        assert len(filtered) == 2
        assert filtered[0].score == 0.9

    def test_drop_when_superseder_present(self):
        new_id = uuid4()
        old_id = uuid4()
        old = _make_summary(id=old_id, score=0.8, superseded_by=new_id)
        new = _make_summary(id=new_id, score=0.9)
        filtered = FactManager.apply_supersession_filter([old, new])
        assert len(filtered) == 1
        assert filtered[0].id == new_id

    def test_soft_penalty_when_superseder_absent(self):
        absent_id = uuid4()
        s = _make_summary(score=1.0, superseded_by=absent_id)
        filtered = FactManager.apply_supersession_filter([s])
        assert len(filtered) == 1
        assert filtered[0].score == pytest.approx(0.3)

    def test_low_confidence_penalty(self):
        s = _make_summary(score=1.0, confidence=0.3)
        filtered = FactManager.apply_supersession_filter([s])
        assert len(filtered) == 1
        assert filtered[0].score == pytest.approx(0.3)

    def test_threshold_boundary_no_penalty(self):
        """Confidence exactly 0.5 should NOT trigger penalty."""
        s = _make_summary(score=1.0, confidence=0.5)
        filtered = FactManager.apply_supersession_filter([s])
        assert filtered[0].score == pytest.approx(1.0)

    def test_resort_by_adjusted_score(self):
        absent_id = uuid4()
        s1 = _make_summary(score=0.5, superseded_by=absent_id)  # -> 0.15
        s2 = _make_summary(score=0.4)  # -> 0.4
        filtered = FactManager.apply_supersession_filter([s1, s2])
        assert filtered[0].score == pytest.approx(0.4)
        assert filtered[1].score == pytest.approx(0.15)

    def test_empty_input(self):
        assert FactManager.apply_supersession_filter([]) == []

    def test_none_score_treated_as_zero(self):
        absent_id = uuid4()
        s = _make_summary(score=None, superseded_by=absent_id)
        filtered = FactManager.apply_supersession_filter([s])
        assert filtered[0].score == pytest.approx(0.0)


# ===========================================================================
# TestTrackAccess
# ===========================================================================

class TestTrackAccess:
    """Test access tracking."""

    @pytest.mark.asyncio
    async def test_empty_list_noop(self):
        db = MagicMock()
        fm = FactManager(db=db, embeddings=None, agent_id="test")
        await fm.track_access([])
        db.session.assert_not_called()

    @pytest.mark.asyncio
    async def test_executes_update(self):
        session = AsyncMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        db = MagicMock()
        db.session = MagicMock(return_value=session)

        fid = uuid4()
        session.scalars = AsyncMock(return_value=[fid])  # the first statement counted it: nothing left to retry
        fm = FactManager(db=db, embeddings=None, agent_id="test")
        await fm.track_access([fid, fid])
        session.scalars.assert_awaited_once()
        session.execute.assert_not_called()
        session.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_swallows_exceptions(self):
        db = MagicMock()
        db.session = MagicMock(side_effect=Exception("db error"))
        fm = FactManager(db=db, embeddings=None, agent_id="test")
        # Should not raise
        await fm.track_access([uuid4()])

    @pytest.mark.postgres_only
    async def test_counts_in_id_order_beside_a_writer(self, db, monkeypatch):
        """A writer locks two facts in id order (as ``_lock_pair`` does) while access counting runs on both. The
        counter locks in that order too: it waits for the writer's first row instead of holding the second (a
        deadlock), and counts both once the writer commits."""
        monkeypatch.setattr(facts_module, "_TRACK_ACCESS_LOCK_MS", 10_000)
        async with _two_facts(db) as (fm, low, high):
            async with db.session() as writer:
                await writer.execute(select(Fact.id).where(Fact.id == low).with_for_update())
                counting = asyncio.create_task(fm.track_access([low, high]))
                await _waits_on(db, await writer.scalar(text("SELECT pg_backend_pid()")), counting, must_wait=True)
                await writer.execute(select(Fact.id).where(Fact.id == high).with_for_update())
                await writer.commit()
            await asyncio.wait_for(counting, timeout=10)
            assert await _counts(db, low, high) == (1, 1)

    @pytest.mark.postgres_only
    async def test_a_foreign_key_to_a_row_does_not_block_its_count(self, db, monkeypatch):
        """Codex: a writer stores a fact contradicting the higher id (a foreign key: KEY SHARE on it), the counter
        runs on both, then the writer updates the lower id. FOR UPDATE would wait on the key share while holding
        the lower row (a deadlock); the counter's NO KEY UPDATE, one row at a time, does not, so both commit and
        count."""
        monkeypatch.setattr(facts_module, "_TRACK_ACCESS_LOCK_MS", 10_000)
        async with _two_facts(db) as (fm, low, high):
            async with db.session() as writer:
                writer.add(Fact(agent_id=fm.agent_id, content="contradicts", active=True, contradiction_of=high))
                await writer.flush()
                counting = asyncio.create_task(fm.track_access([low, high]))
                await _waits_on(db, await writer.scalar(text("SELECT pg_backend_pid()")), counting, must_wait=False)
                update_low = text("UPDATE heart.facts SET confidence = 0.5 WHERE id = :i")
                await asyncio.wait_for(writer.execute(update_low, {"i": low}), timeout=10)
                await writer.commit()
            await asyncio.wait_for(counting, timeout=10)
            assert await _counts(db, low, high) == (1, 1)

    @pytest.mark.postgres_only
    async def test_a_row_held_too_long_is_skipped(self, db, monkeypatch, caplog):
        """Best effort: a row held past the lock timeout loses its increment (logged once, not retried); the other
        row is counted."""
        monkeypatch.setattr(facts_module, "_TRACK_ACCESS_LOCK_MS", 200)
        async with _two_facts(db) as (fm, low, high):
            async with db.session() as writer:
                await writer.execute(select(Fact.id).where(Fact.id == high).with_for_update())
                await asyncio.wait_for(fm.track_access([low, high]), timeout=10)
                await writer.rollback()
            assert await _counts(db, low, high) == (1, 0)
        assert [r.getMessage() for r in caplog.records if "increments dropped" in r.getMessage()] == [
            "F027: access tracking waited too long for a row: 1 increments dropped"
        ]

    @pytest.mark.postgres_only
    async def test_the_retries_share_one_time_budget(self, db, monkeypatch, caplog):
        """Two rows held long: each would wait up to its own lock timeout, but the retries stop at the shared budget
        (an awaited caller's, 300 ms) and drop both, logged once."""
        monkeypatch.setattr(facts_module, "_TRACK_ACCESS_LOCK_MS", 10_000)
        async with _two_facts(db) as (fm, low, high):
            async with db.session() as writer:
                hold = text("UPDATE heart.facts SET confidence = 0.5 WHERE agent_id = :a")
                await writer.execute(hold, {"a": fm.agent_id})
                started = time.monotonic()
                awaited = fm.track_access([low, high], facts_module._TRACK_ACCESS_AWAITED_RETRY_MS)
                await asyncio.wait_for(awaited, timeout=10)
                elapsed = time.monotonic() - started
                await writer.rollback()
            assert await _counts(db, low, high) == (0, 0)
        assert facts_module._TRACK_ACCESS_AWAITED_RETRY_MS == 300
        assert elapsed < 0.6, elapsed
        assert [r.getMessage() for r in caplog.records if "increments dropped" in r.getMessage()] == [
            "F027: access tracking waited too long for a row: 2 increments dropped"
        ]

    @pytest.mark.postgres_only
    async def test_a_bulk_write_in_storage_order_does_not_deadlock_the_counter(self, db, monkeypatch):
        """A bulk write locks rows in storage order (the higher id first here), as the tests' cleanup DELETE and a
        bulk UPDATE do: it holds the higher row, the counter runs on both, then the write takes the lower. A counter
        holding the lower row while it waits for the higher closed a deadlock (CI #1084); one holding no row while
        it waits does not: both commit and both rows count."""
        monkeypatch.setattr(facts_module, "_TRACK_ACCESS_LOCK_MS", 10_000)
        async with _two_facts(db) as (fm, low, high):
            async with db.session() as writer:
                await writer.execute(text("UPDATE heart.facts SET confidence = 0.5 WHERE id = :i"), {"i": high})
                counting = asyncio.create_task(fm.track_access([low, high]))
                await _waits_on(db, await writer.scalar(text("SELECT pg_backend_pid()")), counting, must_wait=True)
                bulk = text("UPDATE heart.facts SET confidence = 0.4 WHERE agent_id = :a")
                await asyncio.wait_for(writer.execute(bulk, {"a": fm.agent_id}), timeout=10)
                await writer.commit()
            await asyncio.wait_for(counting, timeout=10)
            assert await _counts(db, low, high) == (1, 1)

    @pytest.mark.postgres_only
    async def test_an_older_retry_never_moves_the_time_back(self, db, monkeypatch):
        """An older call skips both held rows and waits on the lower; the higher is released and a newer call counts
        it; then the lower is released and the older call counts both. Every increment lands and the higher row
        keeps the newer call's time."""
        monkeypatch.setattr(facts_module, "_TRACK_ACCESS_LOCK_MS", 10_000)
        hold = text("UPDATE heart.facts SET confidence = 0.5 WHERE id = :i")
        async with _two_facts(db) as (fm, low, high):
            async with db.session() as hold_low, db.session() as hold_high:
                await hold_low.execute(hold, {"i": low})
                await hold_high.execute(hold, {"i": high})
                older = asyncio.create_task(fm.track_access([low, high], 10_000))
                await _waits_on(db, await hold_low.scalar(text("SELECT pg_backend_pid()")), older, must_wait=True)
                await hold_high.rollback()
                await asyncio.wait_for(fm.track_access([high]), timeout=10)
                newer_at = await _last_recalled(db, high)
                await hold_low.rollback()
            await asyncio.wait_for(older, timeout=10)
            assert await _counts(db, low, high) == (1, 2)
            assert await _last_recalled(db, low) < newer_at
            assert await _last_recalled(db, high) == newer_at


@asynccontextmanager
async def _two_facts(db):
    """A counter of a fresh agent and its two facts (lower id, higher id), the higher stored first: a scan in
    storage order meets it first."""
    agent = f"track-{uuid4().hex[:12]}"
    low, high = sorted((uuid4(), uuid4()))
    try:
        async with db.session() as s:
            for fid in (high, low):
                s.add(Fact(id=fid, agent_id=agent, content=f"fact {fid}", active=True, recall_count=0))
                await s.flush()
            await s.commit()
        yield FactManager(db=db, embeddings=None, agent_id=agent), low, high
    finally:
        async with db.session() as s:
            await s.execute(text("DELETE FROM heart.facts WHERE agent_id = :a"), {"a": agent})
            await s.commit()


async def _counts(db, low: UUID, high: UUID) -> tuple[int, int]:
    async with db.session() as s:
        counts = dict((await s.execute(select(Fact.id, Fact.recall_count).where(Fact.id.in_((low, high))))).all())
    return counts[low], counts[high]


async def _last_recalled(db, fact_id: UUID) -> datetime:
    async with db.session() as s:
        return await s.scalar(select(Fact.last_recalled_at).where(Fact.id == fact_id))


async def _waits_on(db, writer_pid: int, counting: asyncio.Task, must_wait: bool) -> None:
    """Until a backend waits on a lock ``writer_pid`` holds (``pg_blocking_pids`` over live ``pg_locks``), or,
    unless ``must_wait``, the counter is done. Fails when neither happens."""
    waiting = text("SELECT count(*) FROM pg_locks WHERE NOT granted AND CAST(:w AS int) = ANY(pg_blocking_pids(pid))")
    async with db.session() as probe:
        for _ in range(400):
            if await probe.scalar(waiting, {"w": writer_pid}) or (not must_wait and counting.done()):
                return
            await asyncio.sleep(0.025)
    pytest.fail(f"no backend waited on the writer {writer_pid}")


# ===========================================================================
# TestClassifyFactPair
# ===========================================================================

class TestClassifyFactPair:
    """Test LLM fact pair classifier."""

    @pytest.mark.asyncio
    async def test_returns_none_without_llm(self):
        fm = FactManager(db=MagicMock(), embeddings=None, agent_id="test")
        result = await fm._classify_fact_pair("old", "new")
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_classification(self):
        expected = {"relation": "UPDATE", "current_fact": "new", "confidence": 0.9}
        client = _mock_llm_response(expected)
        fm = FactManager(db=MagicMock(), embeddings=None, agent_id="test")
        fm.set_llm_client(client)
        result = await fm._classify_fact_pair("old content", "new content")
        assert result == expected

    def test_log_verdict_line_has_path_and_action(self, caplog):
        verdict = {"relation": "CONTRADICTION", "current_fact": "old", "confidence": 0.7}
        with caplog.at_level("INFO", logger="nous.heart.facts"):
            FactManager._log_verdict("keyed_sweep", verdict, "edge_written")
        assert caplog.messages == [
            "F027 classifier verdict: path=keyed_sweep relation=CONTRADICTION confidence=0.7"
            " current_fact=old action=edge_written"
        ]

    @pytest.mark.asyncio
    async def test_returns_none_on_failure(self):
        client = AsyncMock()
        client.call = AsyncMock(side_effect=Exception("LLM error"))
        fm = FactManager(db=MagicMock(), embeddings=None, agent_id="test")
        fm.set_llm_client(client)
        result = await fm._classify_fact_pair("old", "new")
        assert result is None


# ===========================================================================
# TestFindContradictionLLMRouting
# ===========================================================================

class TestFindContradictionLLMRouting:
    """Test _find_contradiction with LLM routing."""

    def _make_fm(self, llm_result: dict | None = None) -> FactManager:
        fm = FactManager(db=MagicMock(), embeddings=None, agent_id="test")
        if llm_result is not None:
            client = _mock_llm_response(llm_result)
            fm.set_llm_client(client)
        return fm

    @pytest.mark.asyncio
    async def test_no_candidate_returns_none(self):
        """When SQL returns no row, result is None."""
        fm = self._make_fm()
        session = AsyncMock()
        result_mock = MagicMock()
        result_mock.first.return_value = None
        session.execute = AsyncMock(return_value=result_mock)

        result = await fm._find_contradiction(
            embedding=[0.1] * 1536,
            new_content="test",
            exclude_ids=[],
            session=session,
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_unrelated_returns_none(self, caplog):
        """UNRELATED classification -> return None (no contradiction)."""
        fm = self._make_fm({"relation": "UNRELATED", "current_fact": "new", "confidence": 0.9})
        session = AsyncMock()
        row = SimpleNamespace(id=uuid4(), content="existing", similarity=0.88)
        result_mock = MagicMock()
        result_mock.first.return_value = row
        session.execute = AsyncMock(return_value=result_mock)

        fm._create_graph_edge = AsyncMock()
        fm._get_fact_orm = AsyncMock(return_value=None)

        with caplog.at_level("INFO", logger="nous.heart.facts"):
            result = await fm._find_contradiction(
                embedding=[0.1] * 1536,
                new_content="test",
                exclude_ids=[],
                session=session,
                new_fact_id=uuid4(),
            )
        assert result is None
        assert [m for m in caplog.messages if "classifier verdict" in m] == [
            "F027 classifier verdict: path=scan relation=UNRELATED confidence=0.9 current_fact=new action=discarded"
        ]
        assert "existing" not in caplog.text  # never fact text

    @pytest.mark.asyncio
    async def test_refinement_creates_edge_returns_none(self):
        """REFINEMENT -> create refines edge, return None."""
        fm = self._make_fm({"relation": "REFINEMENT", "current_fact": "new", "confidence": 0.9})
        session = AsyncMock()
        existing_id = uuid4()
        row = SimpleNamespace(id=existing_id, content="existing", similarity=0.88)
        result_mock = MagicMock()
        result_mock.first.return_value = row
        session.execute = AsyncMock(return_value=result_mock)

        fm._create_graph_edge = AsyncMock()
        new_fact_id = uuid4()

        result = await fm._find_contradiction(
            embedding=[0.1] * 1536,
            new_content="test",
            exclude_ids=[],
            session=session,
            new_fact_id=new_fact_id,
        )
        assert result is None
        fm._create_graph_edge.assert_called_once_with(
            new_fact_id, existing_id, "fact", "fact", "refines", 0.8, session,
        )

    @pytest.mark.asyncio
    async def test_contradiction_returns_warning_with_edge(self):
        """CONTRADICTION -> create edge, reduce confidence, return warning."""
        fm = self._make_fm({"relation": "CONTRADICTION", "current_fact": "new", "confidence": 0.9})
        session = AsyncMock()
        existing_id = uuid4()
        row = SimpleNamespace(id=existing_id, content="existing fact", similarity=0.88)
        result_mock = MagicMock()
        result_mock.first.return_value = row
        session.execute = AsyncMock(return_value=result_mock)

        new_fact_id = uuid4()
        new_fact_orm = MagicMock()
        new_fact_orm.contradiction_of = None
        old_fact_orm = MagicMock()
        old_fact_orm.confidence = 0.8

        async def get_fact_orm(fid, _session):
            if fid == new_fact_id:
                return new_fact_orm
            return old_fact_orm

        fm._get_fact_orm = AsyncMock(side_effect=get_fact_orm)
        fm._create_graph_edge = AsyncMock()

        result = await fm._find_contradiction(
            embedding=[0.1] * 1536,
            new_content="contradicting",
            exclude_ids=[],
            session=session,
            new_fact_id=new_fact_id,
        )
        assert result is not None
        assert result.existing_fact_id == existing_id
        # Should have set contradiction_of on new fact
        assert new_fact_orm.contradiction_of == existing_id
        # Should have reduced old fact confidence
        assert old_fact_orm.confidence == pytest.approx(0.6)
        fm._create_graph_edge.assert_called_once()

    @pytest.mark.asyncio
    async def test_low_conf_update_returns_warning(self):
        """UPDATE with low confidence -> fall through to ContradictionWarning."""
        fm = self._make_fm({"relation": "UPDATE", "current_fact": "new", "confidence": 0.5})
        session = AsyncMock()
        existing_id = uuid4()
        row = SimpleNamespace(id=existing_id, content="existing", similarity=0.88)
        result_mock = MagicMock()
        result_mock.first.return_value = row
        session.execute = AsyncMock(return_value=result_mock)

        fm._create_graph_edge = AsyncMock()
        fm._get_fact_orm = AsyncMock(return_value=None)

        result = await fm._find_contradiction(
            embedding=[0.1] * 1536,
            new_content="test",
            exclude_ids=[],
            session=session,
            new_fact_id=uuid4(),
        )
        assert result is not None
        assert result.existing_fact_id == existing_id

    @pytest.mark.asyncio
    async def test_no_llm_returns_warning(self):
        """Without LLM, always return ContradictionWarning when row found."""
        fm = self._make_fm()  # No LLM
        session = AsyncMock()
        existing_id = uuid4()
        row = SimpleNamespace(id=existing_id, content="existing", similarity=0.88)
        result_mock = MagicMock()
        result_mock.first.return_value = row
        session.execute = AsyncMock(return_value=result_mock)

        result = await fm._find_contradiction(
            embedding=[0.1] * 1536,
            new_content="test",
            exclude_ids=[],
            session=session,
        )
        assert result is not None
        assert result.existing_fact_id == existing_id


# ===========================================================================
# TestPhaseStaleScam
# ===========================================================================

class TestPhaseStaleScam:
    """Test _phase_stale_scan in SleepHandler."""

    def _make_handler(self):
        from nous.handlers.sleep_handler import SleepHandler
        brain = MagicMock()
        heart = MagicMock()
        settings = MagicMock()
        settings.background_model = "test-model"
        bus = MagicMock()
        bus.on = MagicMock()
        handler = SleepHandler(brain, heart, settings, bus, llm_client=None)
        # _phase_stale_scan reads settings off heart (not the handler's
        # injected settings) — supply numeric/list values explicitly
        # because MagicMock attribute access returns a MagicMock, which
        # breaks `timedelta(days=...)` and `notin_(...)`.
        heart.settings.stale_scan_age_days = 60
        heart.settings.stale_scan_excluded_categories = ["rule"]
        heart.settings.cluster_consolidation_min_facts = 3
        heart.settings.cluster_consolidation_max_facts = 10
        return handler, heart

    @pytest.mark.asyncio
    async def test_no_stale_returns_true(self):
        handler, heart = self._make_handler()

        session = AsyncMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        scalars_mock = MagicMock()
        scalars_mock.all.return_value = []
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars_mock
        session.execute = AsyncMock(return_value=result_mock)

        heart.db.session = MagicMock(return_value=session)
        heart.agent_id = "test"

        stats = {}
        result = await handler._phase_stale_scan(stats)
        assert result is True
        assert stats["stale_deactivated"] == 0

    @pytest.mark.asyncio
    async def test_deactivates_stale(self):
        handler, heart = self._make_handler()

        fake_fact = MagicMock()
        fake_fact.active = True

        session = AsyncMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        scalars_mock = MagicMock()
        scalars_mock.all.return_value = [fake_fact]
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars_mock
        session.execute = AsyncMock(return_value=result_mock)

        heart.db.session = MagicMock(return_value=session)
        heart.agent_id = "test"

        stats = {}
        result = await handler._phase_stale_scan(stats)
        assert result is True
        assert stats["stale_deactivated"] == 1
        assert fake_fact.active is False

    @pytest.mark.asyncio
    async def test_examined_is_aged_population_not_deactivated_set(self):
        """stale_examined must count the aged population BEFORE the recall
        filter, so the fault detector's changed/examined ratio is not
        identically 1.0.

        Mutation evidence: record ``len(stale_facts)`` as stale_examined and
        this reports 1 instead of 10.
        """
        handler, heart = self._make_handler()

        fake_fact = MagicMock()
        fake_fact.active = True

        session = AsyncMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        count_result = MagicMock()
        count_result.scalar_one.return_value = 10
        scalars_mock = MagicMock()
        scalars_mock.all.return_value = [fake_fact]
        scan_result = MagicMock()
        scan_result.scalars.return_value = scalars_mock
        session.execute = AsyncMock(side_effect=[count_result, scan_result])

        heart.db.session = MagicMock(return_value=session)
        heart.agent_id = "test"

        stats = {}
        result = await handler._phase_stale_scan(stats)
        assert result is True
        assert stats["stale_examined"] == 10
        assert stats["stale_deactivated"] == 1

    @pytest.mark.asyncio
    async def test_exception_returns_false(self):
        handler, heart = self._make_handler()
        heart.db.session = MagicMock(side_effect=Exception("db error"))
        heart.agent_id = "test"

        stats = {}
        result = await handler._phase_stale_scan(stats)
        assert result is False


# ===========================================================================
# TestPhaseClusterConsolidation
# ===========================================================================

class TestPhaseClusterConsolidation:
    """Test _phase_cluster_consolidation in SleepHandler."""

    def _make_handler(self, llm_client=None):
        from nous.handlers.sleep_handler import SleepHandler
        brain = MagicMock()
        heart = MagicMock()
        settings = MagicMock()
        settings.background_model = "test-model"
        bus = MagicMock()
        bus.on = MagicMock()
        handler = SleepHandler(brain, heart, settings, bus, llm_client=llm_client)
        return handler, heart

    @pytest.mark.asyncio
    async def test_no_llm_returns_true(self):
        handler, _ = self._make_handler(llm_client=None)
        stats = {}
        result = await handler._phase_cluster_consolidation(stats)
        assert result is True

    @pytest.mark.asyncio
    async def test_no_clusters_returns_true(self):
        client = _mock_llm_response({})
        handler, heart = self._make_handler(llm_client=client)

        session = AsyncMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        result_mock = MagicMock()
        result_mock.all.return_value = []
        session.execute = AsyncMock(return_value=result_mock)

        heart.db.session = MagicMock(return_value=session)
        heart.agent_id = "test"

        stats = {}
        result = await handler._phase_cluster_consolidation(stats)
        assert result is True
        assert stats["clusters_merged"] == 0

    @pytest.mark.asyncio
    async def test_exception_returns_false(self):
        client = _mock_llm_response({})
        handler, heart = self._make_handler(llm_client=client)
        heart.db.session = MagicMock(side_effect=Exception("db error"))
        heart.agent_id = "test"

        stats = {}
        result = await handler._phase_cluster_consolidation(stats)
        assert result is False

    @pytest.mark.asyncio
    async def test_happy_path_merge(self):
        merge_result = {"should_merge": True, "merged_content": "consolidated fact", "confidence": 0.85}
        client = _mock_llm_response(merge_result)
        handler, heart = self._make_handler(llm_client=client)
        handler._interrupted = False

        # First session: cluster query
        cluster_session = AsyncMock()
        cluster_session.__aenter__ = AsyncMock(return_value=cluster_session)
        cluster_session.__aexit__ = AsyncMock(return_value=False)
        cluster_result = MagicMock()
        cluster_result.all.return_value = [("test_subject", 3, None)]  # subject, count, mixed_periods fingerprint
        cluster_session.execute = AsyncMock(return_value=cluster_result)

        # Second session: fact fetch
        fact1 = MagicMock()
        fact1.id = uuid4()
        fact1.category = "technical"
        fact1.content = "fact 1"
        fact1.created_at = datetime.now(UTC)
        fact2 = MagicMock()
        fact2.id = uuid4()
        fact2.category = "technical"
        fact2.content = "fact 2"
        fact2.created_at = datetime.now(UTC)
        fact3 = MagicMock()
        fact3.id = uuid4()
        fact3.category = "technical"
        fact3.content = "fact 3"
        fact3.created_at = datetime.now(UTC)

        fact_session = AsyncMock()
        fact_session.__aenter__ = AsyncMock(return_value=fact_session)
        fact_session.__aexit__ = AsyncMock(return_value=False)
        fact_scalars = MagicMock()
        fact_scalars.all.return_value = [fact1, fact2, fact3]
        fact_result = MagicMock()
        fact_result.scalars.return_value = fact_scalars
        fact_session.execute = AsyncMock(return_value=fact_result)

        # Third session: deactivate originals
        deactivate_session = AsyncMock()
        deactivate_session.__aenter__ = AsyncMock(return_value=deactivate_session)
        deactivate_session.__aexit__ = AsyncMock(return_value=False)
        # Return a FRESH orm mock per fact with superseded_by=None so the loop
        # actually proceeds to the deactivate + supersedes-edge write (a single
        # shared mock would have superseded_by set to a truthy MagicMock and
        # short-circuit every iteration, never exercising the path).
        def _make_orm(*_a, **_k):
            m = MagicMock()
            m.superseded_by = None
            return m
        deactivate_session.get = AsyncMock(side_effect=_make_orm)

        # Mock learn to return a FactDetail-like object
        merged_detail = MagicMock()
        merged_detail.id = uuid4()
        merged_detail.confirmation_count = 0  # a fresh insert, not a confirmed third fact
        heart.learn = AsyncMock(return_value=merged_detail)
        # 2026-06-13 audit: cluster consolidation now writes the supersedes edge.
        heart.link_facts = AsyncMock()
        # codex P2 round 9: merged fact now inherits subject_key/attribute_key
        # + entity_keys from the cluster members before they're deactivated.
        heart.facts.inherit_conflict_slot_keys = AsyncMock()

        # db.session returns different sessions on each call
        call_count = 0

        def session_factory():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return cluster_session
            elif call_count == 2:
                return fact_session
            else:
                return deactivate_session

        heart.db.session = session_factory
        heart.agent_id = "test"

        stats = {}
        result = await handler._phase_cluster_consolidation(stats)
        assert result is True
        assert stats["clusters_merged"] == 1
        heart.learn.assert_called_once()
        assert {call.args[1]["old"] for call in deactivate_session.execute.await_args_list} == {
            call.args[1] for call in heart.link_facts.await_args_list
        }
        # All 3 originals superseded by the merged fact → 3 supersedes edges.
        assert heart.link_facts.await_count == 3
        for call in heart.link_facts.await_args_list:
            assert call.args[0] == merged_detail.id  # source = superseding fact
            assert call.args[2] == "supersedes"

class TestSleepPhaseRegistration:
    """Test that F027 phases are registered in _run_sleep."""

    def _make_handler(self):
        from nous.handlers.sleep_handler import SleepHandler
        brain = MagicMock()
        heart = MagicMock()
        settings = MagicMock()
        settings.background_model = "test-model"
        bus = MagicMock()
        bus.on = MagicMock()
        bus.emit = AsyncMock()
        handler = SleepHandler(brain, heart, settings, bus, llm_client=None)
        return handler

    @pytest.mark.asyncio
    async def test_stale_scan_in_phases(self):
        handler = self._make_handler()
        # Stub all phases to succeed
        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=True)
        handler._phase_compress = AsyncMock(return_value=True)
        handler._phase_reflect = AsyncMock(return_value=True)
        handler._phase_resolve_contradictions = AsyncMock(return_value=True)
        handler._phase_stale_scan = AsyncMock(return_value=True)
        handler._phase_cluster_consolidation = AsyncMock(return_value=True)
        handler._phase_generalize = AsyncMock(return_value=True)
        handler._phase_evolve_rubric = AsyncMock(return_value=True)

        event = MagicMock()
        event.agent_id = "test"
        event.trace_id = None
        event.event_id = uuid4()

        await handler._run_sleep(event)
        handler._phase_stale_scan.assert_called_once()

    @pytest.mark.asyncio
    async def test_cluster_consolidation_in_phases(self):
        handler = self._make_handler()
        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=True)
        handler._phase_compress = AsyncMock(return_value=True)
        handler._phase_reflect = AsyncMock(return_value=True)
        handler._phase_resolve_contradictions = AsyncMock(return_value=True)
        handler._phase_stale_scan = AsyncMock(return_value=True)
        handler._phase_cluster_consolidation = AsyncMock(return_value=True)
        handler._phase_generalize = AsyncMock(return_value=True)
        handler._phase_evolve_rubric = AsyncMock(return_value=True)

        event = MagicMock()
        event.agent_id = "test"
        event.trace_id = None
        event.event_id = uuid4()

        await handler._run_sleep(event)
        handler._phase_cluster_consolidation.assert_called_once()


@pytest.mark.postgres_only
class TestClusterConsolidationTier1Exclusion:
    """#592: cluster_consolidation bypasses admission, so a tier-1 (person /
    preference / rule) fact is never a cluster member: a tier-1 cluster is left
    alone (its facts stay in the User Profile), and a mixed subject merges only
    its other facts."""

    async def test_tier1_facts_are_never_merged(self, heart):
        from sqlalchemy import select, text

        from nous.handlers.sleep_handler import SleepHandler
        from nous.storage.models import Fact

        agent_id = f"test-592-{uuid4()}"
        orig_heart_agent, orig_facts_agent = heart.agent_id, heart.facts.agent_id
        heart.agent_id = agent_id
        heart.facts.agent_id = agent_id
        pref_ids = [uuid4() for _ in range(3)]
        rule_ids = [uuid4() for _ in range(2)]
        concept_ids = [uuid4() for _ in range(3)]
        try:
            async with heart.db.session() as s:
                rows = [(fid, "user coffee", "preference") for fid in pref_ids]
                rows += [(fid, "deploy pipeline", "rule") for fid in rule_ids]
                rows += [(fid, "deploy pipeline", "concept") for fid in concept_ids]
                for i, (fid, subject, category) in enumerate(rows):
                    s.add(
                        Fact(
                            id=fid,
                            agent_id=agent_id,
                            subject=subject,
                            content=f"{subject} observation {i}",
                            category=category,
                            source="fact_extractor",
                            active=True,
                            embedding=await heart._embeddings.embed(f"{subject} seed {i}"),
                        )
                    )
                await s.commit()

            # LLM that approves a merge of whatever cluster it is shown.
            llm = MagicMock()
            resp = MagicMock()
            resp.content = [
                {
                    "type": "tool_use",
                    "id": "t",
                    "name": "merge_facts",
                    "input": {
                        "should_merge": True,
                        "merged_content": "Consolidated deploy pipeline fact.",
                        "confidence": 0.9,
                    },
                }
            ]
            llm.call = AsyncMock(return_value=resp)
            bus = MagicMock()
            bus.emit = AsyncMock()

            handler = SleepHandler(MagicMock(), heart, heart.settings, bus, llm)
            assert await handler._phase_cluster_consolidation({})

            async with heart.db.session() as check:
                for fid in pref_ids + rule_ids:
                    f = await check.get(Fact, fid)
                    assert f is not None and f.active is True, f"tier-1 fact {fid} was merged"
                for fid in concept_ids:
                    f = await check.get(Fact, fid)
                    assert f is not None and f.active is False, "the non-tier-1 members still consolidate"
                    assert f.deactivation_reason == "merged" and f.deactivated_at is not None
                merged_q = select(Fact).where(Fact.agent_id == agent_id, Fact.source == "cluster_consolidation")
                merged = (await check.execute(merged_q)).scalars().all()
                assert [m.category for m in merged] == ["concept"]
        finally:
            heart.agent_id = orig_heart_agent
            heart.facts.agent_id = orig_facts_agent
            async with heart.db.session() as s:
                await s.execute(text("DELETE FROM heart.facts WHERE agent_id = :a"), {"a": agent_id})
                await s.commit()
