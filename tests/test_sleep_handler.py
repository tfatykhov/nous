"""Tests for sleep handler fixes (#173) and manual trigger endpoint.

Covers:
- Phase bool returns (success, failure, no-op)
- phases_completed accuracy (failed phase excluded)
- sleep_completed event includes facts_created, procedures_created, censors_retired
- is_sleeping property
- exc_info=True on warning logs
- POST /sleep/trigger endpoint (200, 409, event emission)
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import delete

from nous.events import Event, EventBus
from nous.heart.schemas import FactInput


# ---------------------------------------------------------------------------
# Helpers (same patterns as test_event_bus.py)
# ---------------------------------------------------------------------------


def _make_event(
    event_type: str = "test_event",
    agent_id: str = "test-agent",
    data: dict | None = None,
    session_id: str | None = "sess-1",
) -> Event:
    return Event(
        type=event_type,
        agent_id=agent_id,
        data=data or {},
        session_id=session_id,
    )


def _mock_settings(**overrides) -> MagicMock:
    s = MagicMock()
    s.background_model = "claude-sonnet-4-5-20250514"
    s.anthropic_api_key = "sk-ant-test-key"
    s.anthropic_auth_token = ""
    s.agent_id = "test-agent"
    s.sleep_enabled = True
    # F035.6: default the audit kill-switch OFF so _run_sleep tests don't
    # spin up an auditor against the AsyncMock db (matches the real default).
    s.consolidation_audit_enabled = False
    s.consolidation_audit_retention_days = 30
    s.consolidation_audit_max_inflight = 32
    # Task 6: pin the LLM input caps to their real defaults so tests that
    # drive _phase_reflect / _phase_resolve_contradictions without overrides
    # slice with an int, not a MagicMock attribute.
    s.sleep_reflection_summary_chars = 500
    s.sleep_reflection_hours = 24
    s.sleep_contradiction_fact_chars = 1000
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _mock_llm_client(text: str = "", status_code: int = 200) -> AsyncMock:
    """Create a mock LLM client that returns text response (legacy format)."""
    client = AsyncMock()
    if status_code == 200:
        response = MagicMock()
        response.content = [{"type": "text", "text": text}]
        client.call = AsyncMock(return_value=response)
    else:
        client.call = AsyncMock(side_effect=RuntimeError(f"API error ({status_code})"))
    return client


def _mock_llm_client_structured(tool_input: dict, tool_name: str = "store_reflection") -> AsyncMock:
    """Create a mock LLM client that returns tool_use structured response."""
    client = AsyncMock()
    response = MagicMock()
    response.content = [
        {"type": "tool_use", "id": "toolu_mock", "name": tool_name, "input": tool_input}
    ]
    client.call = AsyncMock(return_value=response)
    return client


def _make_sleep_handler(brain=None, heart=None, settings=None, bus=None, llm_client=None):
    from nous.handlers.sleep_handler import SleepHandler

    brain = brain or AsyncMock()
    heart = heart or AsyncMock()
    settings = settings or _mock_settings()
    bus = bus or MagicMock(spec=EventBus)
    bus.on = MagicMock()
    bus.emit = AsyncMock()
    llm_client = llm_client or _mock_llm_client()
    handler = SleepHandler(brain, heart, settings, bus, llm_client)
    return handler, brain, heart, bus, llm_client


# ===========================================================================
# TestPhaseBoolReturns
# ===========================================================================


class TestPhaseBoolReturns:
    """Phase methods return True on success/no-op, False on exception."""

    @pytest.mark.asyncio
    async def test_review_returns_true_on_success(self):
        handler, brain, heart, bus, _ = _make_sleep_handler()
        brain.list_decisions = AsyncMock(return_value=([], 0))
        result = await handler._phase_review_decisions()
        assert result is True

    @pytest.mark.asyncio
    async def test_review_returns_false_on_exception(self):
        handler, brain, heart, bus, _ = _make_sleep_handler()
        brain.list_decisions = AsyncMock(side_effect=RuntimeError("db error"))
        result = await handler._phase_review_decisions()
        assert result is False

    @pytest.mark.asyncio
    async def test_prune_returns_true(self):
        handler, *_ = _make_sleep_handler()
        result = await handler._phase_prune()
        assert result is True

    @pytest.mark.asyncio
    async def test_compress_returns_true_no_llm(self):
        """No-op (no LLM client) returns True, not False."""
        handler, *_ = _make_sleep_handler(llm_client=None)
        # Remove LLM client
        handler._llm = None
        result = await handler._phase_compress()
        assert result is True

    @pytest.mark.asyncio
    async def test_compress_returns_true_with_llm(self):
        handler, *_ = _make_sleep_handler()
        result = await handler._phase_compress()
        assert result is True

    @pytest.mark.asyncio
    async def test_reflect_returns_true_no_llm(self):
        """No-op (no LLM client) returns True."""
        handler, *_ = _make_sleep_handler()
        handler._llm = None
        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_reflect(sleep_stats)
        assert result is True

    @pytest.mark.asyncio
    async def test_reflect_returns_true_few_episodes(self):
        """No-op (not enough episodes) returns True."""
        handler, brain, heart, bus, _ = _make_sleep_handler()
        ep1 = MagicMock()
        ep1.summary = "Single episode"
        heart.list_episodes = AsyncMock(return_value=[ep1])
        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_reflect(sleep_stats)
        assert result is True

    @pytest.mark.asyncio
    async def test_reflect_returns_false_on_exception(self):
        handler, brain, heart, bus, llm_client = _make_sleep_handler()
        # Make list_episodes raise to trigger the except block
        heart.list_episodes = AsyncMock(side_effect=RuntimeError("db error"))
        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_reflect(sleep_stats)
        assert result is False

    @pytest.mark.asyncio
    async def test_generalize_returns_true_no_learner(self):
        """No procedure learner = no-op = True."""
        handler, *_ = _make_sleep_handler()
        handler._procedure_learner = None
        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_generalize(sleep_stats)
        assert result is True

    @pytest.mark.asyncio
    async def test_generalize_returns_true_on_success(self):
        handler, *_ = _make_sleep_handler()
        handler._procedure_learner = AsyncMock()
        handler._procedure_learner.run_sleep_learning = AsyncMock(
            return_value={"decisions_learned": 2, "episodes_learned": 1, "weak_reviewed": 0}
        )
        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_generalize(sleep_stats)
        assert result is True

    @pytest.mark.asyncio
    async def test_generalize_returns_false_on_exception(self):
        handler, *_ = _make_sleep_handler()
        handler._procedure_learner = AsyncMock()
        handler._procedure_learner.run_sleep_learning = AsyncMock(
            side_effect=RuntimeError("learner crash")
        )
        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_generalize(sleep_stats)
        assert result is False


# ===========================================================================
# TestPhasesCompleted
# ===========================================================================


class TestPhasesCompleted:
    """phases_completed only includes phases that returned True."""

    @pytest.mark.asyncio
    async def test_failed_phase_excluded_from_phases_completed(self):
        handler, brain, heart, bus, _ = _make_sleep_handler()
        # review succeeds, prune fails, rest succeed
        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=False)
        handler._phase_compress = AsyncMock(return_value=True)
        handler._phase_reflect = AsyncMock(return_value=True)
        handler._phase_resolve_contradictions = AsyncMock(return_value=True)
        handler._phase_sweep_key_conflicts = AsyncMock(return_value=True)  # R2.1 sleep hook
        handler._phase_graph_densification = AsyncMock(return_value=True)
        handler._phase_recover_abandoned_episodes = AsyncMock(return_value=True)
        handler._phase_generalize = AsyncMock(return_value=True)
        handler._phase_evolve_rubric = AsyncMock(return_value=True)

        await handler._run_sleep(_make_event("sleep_started"))

        emitted = bus.emit.call_args[0][0]
        assert "review" in emitted.data["phases_completed"]
        assert "prune" not in emitted.data["phases_completed"]
        assert "compress" in emitted.data["phases_completed"]
        assert "reflect" in emitted.data["phases_completed"]
        assert "resolve_contradictions" in emitted.data["phases_completed"]
        assert "sweep_key_conflicts" in emitted.data["phases_completed"]
        assert "graph_densification" in emitted.data["phases_completed"]
        assert "recover_abandoned_episodes" in emitted.data["phases_completed"]
        assert "generalize" in emitted.data["phases_completed"]
        # F065 Phase 2: prune_hub_snapshots runs after prune_dead_edges
        # and is included when graph_hub_snapshot_retention_days > 0 (default).
        assert "prune_hub_snapshots" in emitted.data["phases_completed"]
        assert len(emitted.data["phases_completed"]) == 10

    @pytest.mark.asyncio
    async def test_all_phases_succeed_all_in_phases_completed(self, monkeypatch):
        handler, brain, heart, bus, _ = _make_sleep_handler()
        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=True)
        handler._phase_compress = AsyncMock(return_value=True)
        handler._phase_reflect = AsyncMock(return_value=True)
        handler._phase_resolve_contradictions = AsyncMock(return_value=True)
        handler._phase_sweep_key_conflicts = AsyncMock(return_value=True)  # R2.1 sleep hook
        handler._phase_graph_densification = AsyncMock(return_value=True)
        handler._phase_recover_abandoned_episodes = AsyncMock(return_value=True)
        handler._phase_generalize = AsyncMock(return_value=True)
        handler._phase_evolve_rubric = AsyncMock(return_value=True)
        handler._phase_prune_hub_snapshots = AsyncMock(return_value=True)  # F065 Phase 2

        await handler._run_sleep(_make_event("sleep_started"))

        emitted = bus.emit.call_args[0][0]
        # F065 Phase 2 adds prune_hub_snapshots + R2.1 adds sweep_key_conflicts → 11 phases.
        assert len(emitted.data["phases_completed"]) == 11
        assert "dreaming" not in emitted.data
        handler._settings.dreaming_mode = "shadow"
        handler._entity_profile_writer = MagicMock()
        handler._phase_entity_profile = AsyncMock(return_value=True)
        heart.dreaming.sleep = AsyncMock(return_value={"outcome": "ok", "calls": 1})
        await handler._run_sleep(_make_event("sleep_started"))
        stats = bus.emit.call_args[0][0].data
        assert stats["phases_completed"][-2:] == ["entity_profile", "dreaming"]
        assert stats["dreaming"]["calls"] == 1
        assert "shelf_life" not in stats

        label = AsyncMock(return_value={"outcome": "ok", "calls": 1})
        monkeypatch.setattr("nous.heart.shelf_life.label_during_sleep", label)
        handler._settings.shelf_life_mode = "shadow"
        await handler._run_sleep(_make_event("sleep_started"))
        stats = bus.emit.call_args[0][0].data
        assert stats["phases_completed"][-2:] == ["dreaming", "shelf_life"]
        handler._settings.dreaming_mode = "off"
        await handler._run_sleep(_make_event("sleep_started"))
        stats = bus.emit.call_args[0][0].data
        assert stats["phases_completed"][-2:] == ["entity_profile", "shelf_life"]
        assert stats["shelf_life"]["calls"] == 1 and label.await_count == 2


# ===========================================================================
# TestSleepStats
# ===========================================================================


class TestSleepStats:
    """sleep_completed event includes facts_created, procedures_created, censors_retired."""

    @pytest.mark.asyncio
    async def test_sleep_completed_includes_stats_keys(self):
        handler, brain, heart, bus, _ = _make_sleep_handler()
        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=True)
        handler._phase_compress = AsyncMock(return_value=True)
        handler._phase_reflect = AsyncMock(return_value=True)
        handler._phase_generalize = AsyncMock(return_value=True)

        await handler._run_sleep(_make_event("sleep_started"))

        emitted = bus.emit.call_args[0][0]
        assert "facts_created" in emitted.data
        assert "procedures_created" in emitted.data
        assert "censors_retired" in emitted.data
        assert emitted.data["facts_created"] == 0
        assert emitted.data["procedures_created"] == 0
        assert emitted.data["censors_retired"] == 0

    @pytest.mark.asyncio
    async def test_reflect_increments_facts_created(self):
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        ep1 = MagicMock()
        ep1.summary = "Episode about Python testing"
        ep2 = MagicMock()
        ep2.summary = "Episode about async patterns"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        # learn returns a mock (not FactRejected) — counts as stored
        heart.learn = AsyncMock(return_value=MagicMock())
        heart.search_facts = AsyncMock(return_value=[])

        reflection_json = {
            "patterns": [], "lessons": [], "connections": [], "gaps": [],
            "summary": "Testing patterns",
            "facts": [
                {"subject": "testing", "content": "Use pytest", "category": "tool"},
                {"subject": "async", "content": "Use asyncio", "category": "technical"},
            ],
        }
        llm_client.call = AsyncMock(return_value=MagicMock(
            content=[{"type": "tool_use", "id": "toolu_1", "name": "store_reflection", "input": reflection_json}]
        ))

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        await handler._phase_reflect(sleep_stats)

        assert sleep_stats["facts_created"] == 2

    @pytest.mark.asyncio
    async def test_generalize_increments_procedures_created(self):
        handler, *_ = _make_sleep_handler()
        handler._procedure_learner = AsyncMock()
        handler._procedure_learner.run_sleep_learning = AsyncMock(
            return_value={"decisions_learned": 3, "episodes_learned": 1, "weak_reviewed": 0}
        )

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        await handler._phase_generalize(sleep_stats)

        # After #188 fix: counts decisions_learned (3) + episodes_learned (1) = 4
        assert sleep_stats["procedures_created"] == 4

    @pytest.mark.asyncio
    async def test_full_sleep_propagates_stats_to_event(self):
        """End-to-end: reflect creates facts, generalize creates procedures, event has both."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=True)
        handler._phase_compress = AsyncMock(return_value=True)

        # Reflect: will store 1 fact
        ep1 = MagicMock()
        ep1.summary = "Episode 1"
        ep2 = MagicMock()
        ep2.summary = "Episode 2"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.learn = AsyncMock(return_value=MagicMock())
        heart.search_facts = AsyncMock(return_value=[])
        reflection_json = {
            "patterns": [], "lessons": [], "connections": [], "gaps": [],
            "summary": "Reflection",
            "facts": [{"subject": "x", "content": "y", "category": "concept"}],
        }
        llm_client.call = AsyncMock(return_value=MagicMock(
            content=[{"type": "tool_use", "id": "toolu_1", "name": "store_reflection", "input": reflection_json}]
        ))

        # Generalize: will create 2 procedures
        handler._procedure_learner = AsyncMock()
        handler._procedure_learner.run_sleep_learning = AsyncMock(
            return_value={"decisions_learned": 2, "episodes_learned": 0, "weak_reviewed": 0}
        )

        await handler._run_sleep(_make_event("sleep_started"))

        emitted = bus.emit.call_args[0][0]
        assert emitted.data["facts_created"] == 1
        assert emitted.data["procedures_created"] == 2
        assert emitted.data["censors_retired"] == 0


# ===========================================================================
# TestIsSleeping
# ===========================================================================


class TestIsSleeping:
    """is_sleeping property."""

    def test_is_sleeping_false_initially(self):
        handler, *_ = _make_sleep_handler()
        assert handler.is_sleeping is False

    @pytest.mark.asyncio
    async def test_is_sleeping_true_during_sleep(self):
        handler, brain, heart, bus, _ = _make_sleep_handler()
        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=True)
        handler._phase_compress = AsyncMock(return_value=True)
        handler._phase_reflect = AsyncMock(return_value=True)
        handler._phase_generalize = AsyncMock(return_value=True)

        # Manually set sleeping state
        handler._sleeping = True
        assert handler.is_sleeping is True

    @pytest.mark.asyncio
    async def test_is_sleeping_false_after_sleep(self):
        handler, brain, heart, bus, _ = _make_sleep_handler()
        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=True)
        handler._phase_compress = AsyncMock(return_value=True)
        handler._phase_reflect = AsyncMock(return_value=True)
        handler._phase_generalize = AsyncMock(return_value=True)

        await handler._run_sleep(_make_event("sleep_started"))
        assert handler.is_sleeping is False


# ===========================================================================
# TestExcInfo
# ===========================================================================


class TestExcInfo:
    """Exception handlers use exc_info=True for tracebacks."""

    @pytest.mark.asyncio
    async def test_review_logs_with_exc_info(self, caplog):
        handler, brain, *_ = _make_sleep_handler()
        brain.list_decisions = AsyncMock(side_effect=RuntimeError("db error"))

        with caplog.at_level(logging.WARNING, logger="nous.handlers.sleep_handler"):
            await handler._phase_review_decisions()

        assert "Decision review phase failed" in caplog.text
        # Verify exc_info was used — traceback should be in the log
        assert "RuntimeError: db error" in caplog.text

    @pytest.mark.asyncio
    async def test_prune_logs_with_exc_info(self, caplog):
        """Prune is a stub so it's hard to make it fail — but we test the structure."""
        # The prune phase is a stub that just logs debug, so it won't fail normally.
        # We verify the code path exists by checking the handler has the right pattern.
        from nous.handlers.sleep_handler import SleepHandler
        import inspect
        source = inspect.getsource(SleepHandler._phase_prune)
        assert "exc_info=True" in source

    @pytest.mark.asyncio
    async def test_compress_logs_with_exc_info(self):
        from nous.handlers.sleep_handler import SleepHandler
        import inspect
        source = inspect.getsource(SleepHandler._phase_compress)
        assert "exc_info=True" in source

    @pytest.mark.asyncio
    async def test_reflect_logs_with_exc_info(self, caplog):
        handler, brain, heart, bus, llm_client = _make_sleep_handler()
        # Make list_episodes raise to trigger the except block directly
        heart.list_episodes = AsyncMock(side_effect=RuntimeError("db error"))

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        with caplog.at_level(logging.WARNING, logger="nous.handlers.sleep_handler"):
            await handler._phase_reflect(sleep_stats)

        assert "Reflection phase failed" in caplog.text
        assert "RuntimeError: db error" in caplog.text

    @pytest.mark.asyncio
    async def test_generalize_logs_with_exc_info(self, caplog):
        handler, *_ = _make_sleep_handler()
        handler._procedure_learner = AsyncMock()
        handler._procedure_learner.run_sleep_learning = AsyncMock(
            side_effect=RuntimeError("learner error")
        )

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        with caplog.at_level(logging.WARNING, logger="nous.handlers.sleep_handler"):
            await handler._phase_generalize(sleep_stats)

        assert "Generalize phase" in caplog.text
        assert "RuntimeError: learner error" in caplog.text

    @pytest.mark.asyncio
    async def test_reflect_exception_simplified(self):
        """Verify the except clause is 'except Exception:' not 'except (json.JSONDecodeError, Exception):'."""
        from nous.handlers.sleep_handler import SleepHandler
        import inspect
        source = inspect.getsource(SleepHandler._phase_reflect)
        assert "json.JSONDecodeError" not in source


# ===========================================================================
# TestSleepTriggerEndpoint
# ===========================================================================


class TestSleepTriggerEndpoint:
    """POST /sleep/trigger endpoint tests."""

    def _make_app(self, sleep_handler=None, bus=None):
        from f099_support import OWNER_DIGEST, OWNER_HEADERS
        from starlette.testclient import TestClient

        from nous.api.rest import create_app

        runner = MagicMock()
        runner._conversations = {}
        brain = AsyncMock()
        heart = AsyncMock()
        cognitive = AsyncMock()
        database = AsyncMock()
        # The trigger requires the owner's or the proxy's secret: the client sends the owner's.
        settings = _mock_settings(owner_route_secret_sha256=OWNER_DIGEST)

        bus = bus or MagicMock(spec=EventBus)
        bus.emit = AsyncMock()

        app = create_app(
            runner=runner,
            brain=brain,
            heart=heart,
            cognitive=cognitive,
            database=database,
            settings=settings,
            bus=bus,
            sleep_handler=sleep_handler,
        )
        return TestClient(app, headers=OWNER_HEADERS), bus, settings

    def test_trigger_returns_200(self):
        sleep_handler = MagicMock()
        sleep_handler.is_sleeping = False
        client, bus, settings = self._make_app(sleep_handler=sleep_handler)

        response = client.post("/sleep/trigger")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "started"
        assert data["message"] == "Sleep cycle triggered"

    def test_trigger_returns_409_if_already_sleeping(self):
        sleep_handler = MagicMock()
        sleep_handler.is_sleeping = True
        client, bus, settings = self._make_app(sleep_handler=sleep_handler)

        response = client.post("/sleep/trigger")
        assert response.status_code == 409
        assert "already in progress" in response.json()["error"]

    def test_trigger_emits_sleep_started_with_manual_flag(self):
        sleep_handler = MagicMock()
        sleep_handler.is_sleeping = False
        bus = MagicMock(spec=EventBus)
        bus.emit = AsyncMock()
        client, bus, settings = self._make_app(sleep_handler=sleep_handler, bus=bus)

        client.post("/sleep/trigger")

        bus.emit.assert_called_once()
        emitted = bus.emit.call_args[0][0]
        assert emitted.type == "sleep_started"
        assert emitted.data["manual"] is True
        assert emitted.agent_id == settings.agent_id

    def test_trigger_returns_503_if_no_sleep_handler(self):
        client, _, _ = self._make_app(sleep_handler=None)

        response = client.post("/sleep/trigger")
        assert response.status_code == 503


# ===========================================================================
# Regression: Issue #188
# ===========================================================================


class TestProcedureStatsCountBothPathways:
    """Regression #188 Bug 2: procedures_created must count both pathways."""

    @pytest.mark.asyncio
    async def test_procedures_created_includes_episodes(self):
        """procedures_created must sum decisions_learned + episodes_learned."""
        handler, brain, heart, bus, _ = _make_sleep_handler()
        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=True)
        handler._phase_compress = AsyncMock(return_value=True)
        handler._phase_reflect = AsyncMock(return_value=True)

        handler._procedure_learner = AsyncMock()
        handler._procedure_learner.run_sleep_learning = AsyncMock(
            return_value={"decisions_learned": 2, "episodes_learned": 3, "weak_reviewed": 1}
        )

        await handler._run_sleep(_make_event("sleep_started"))

        emitted = bus.emit.call_args[0][0]
        # Must be 2 + 3 = 5, not just 2
        assert emitted.data["procedures_created"] == 5

    @pytest.mark.asyncio
    async def test_lesson_gate_counts_reach_the_sleep_completed_event(self):
        """A gate that rejects every extraction must be visible, not just logged."""
        handler, brain, heart, bus, _ = _make_sleep_handler()
        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=True)
        handler._phase_compress = AsyncMock(return_value=True)
        handler._phase_reflect = AsyncMock(return_value=True)

        handler._procedure_learner = AsyncMock()
        handler._procedure_learner.run_sleep_learning = AsyncMock(
            return_value={
                "decisions_learned": 0,
                "episodes_learned": 0,
                "weak_reviewed": 1,
                "no_entry": 2,
                "gate_rejected": 3,
                "confounded": 1,
                "covered": 5,
                "llm_failed": 4,
            }
        )

        await handler._run_sleep(_make_event("sleep_started"))

        emitted = bus.emit.call_args[0][0]
        assert emitted.data["procedure_gate"] == {
            "no_entry": 2,
            "gate_rejected": 3,
            "confounded": 1,
            "covered": 5,
            "llm_failed": 4,
        }

    @pytest.mark.asyncio
    async def test_lesson_gate_counts_are_not_summed_as_attempted_mutations(self):
        """The consolidation audit sums every int in sleep_stats; the gate counts must not be ints there."""
        from nous.handlers.consolidation_audit import _sum_totals

        handler, brain, heart, bus, _ = _make_sleep_handler()
        handler._procedure_learner = AsyncMock()
        handler._procedure_learner.run_sleep_learning = AsyncMock(
            return_value={"decisions_learned": 1, "episodes_learned": 0, "gate_rejected": 3, "llm_failed": 4}
        )
        sleep_stats = {"procedures_created": 0}

        await handler._phase_generalize(sleep_stats)

        assert _sum_totals(sleep_stats) == 1


# ===========================================================================
# TestStructuredReflection (Issue #233)
# ===========================================================================


class TestStructuredReflection:
    """Issue #233: _phase_reflect uses tool_use trick for structured output."""

    @pytest.mark.asyncio
    async def test_reflect_calls_structured_llm(self):
        """_phase_reflect should use call_background_llm_structured, not call_background_llm."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        ep1 = MagicMock()
        ep1.summary = "Episode about Python testing"
        ep2 = MagicMock()
        ep2.summary = "Episode about async patterns"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.learn = AsyncMock(return_value=MagicMock())
        heart.search_facts = AsyncMock(return_value=[])

        # Mock the structured response (tool_use block)
        reflection = {
            "patterns": ["Pattern 1"], "lessons": ["Lesson 1"],
            "connections": [], "gaps": [],
            "summary": "Test reflection",
            "facts": [{"subject": "test", "content": "Test fact", "category": "technical"}],
        }
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "toolu_1", "name": "store_reflection", "input": reflection}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_reflect(sleep_stats)

        assert result is True
        assert sleep_stats["facts_created"] == 1
        # Verify tool_choice was in the payload
        payload = llm_client.call.call_args[0][0]
        assert "tool_choice" in payload
        assert payload["tool_choice"]["name"] == "store_reflection"

    @pytest.mark.asyncio
    async def test_reflect_stores_patterns_and_lessons(self):
        """Patterns and lessons from structured output are logged correctly."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        ep1 = MagicMock()
        ep1.summary = "Episode 1 about testing"
        ep2 = MagicMock()
        ep2.summary = "Episode 2 about debugging"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.learn = AsyncMock(return_value=MagicMock())
        heart.search_facts = AsyncMock(return_value=[])

        reflection = {
            "patterns": ["Users ask about testing frequently", "Debugging sessions are long"],
            "lessons": ["Pytest fixtures save time", "Async debugging is harder"],
            "connections": ["Testing and debugging are related"],
            "gaps": ["Need better error messages"],
            "summary": "Productive day of testing and debugging",
            "facts": [],
        }
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "toolu_1", "name": "store_reflection", "input": reflection}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_reflect(sleep_stats)

        assert result is True

    @pytest.mark.asyncio
    async def test_reflect_never_stores_category_rule(self):
        """2026-07-24 pollution fix: sleep reflections produce LESSONS — an LLM
        'rule' category is mapped to 'technical' (structured path) and the
        lessons loop stores technical (was hardcoded rule). Genuine user rules
        never arrive via sleep reflection; 'rule' polluted the Tier-1 profile."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        ep1 = MagicMock()
        ep1.summary = "Episode 1 about testing"
        ep2 = MagicMock()
        ep2.summary = "Episode 2 about debugging"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.learn = AsyncMock(return_value=MagicMock())
        heart.search_facts = AsyncMock(return_value=[])

        reflection = {
            "patterns": [],
            "lessons": ["Single-session lessons should age out"],
            "connections": [],
            "gaps": [],
            "summary": "Test reflection summary",
            "facts": [
                {"subject": "s1", "content": "LLM mislabeled lesson", "category": "rule"},
                {"subject": "s2", "content": "A genuine preference", "category": "preference"},
            ],
        }
        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        with patch(
            "nous.handlers.sleep_handler.call_background_llm_structured", AsyncMock(return_value=reflection)
        ):
            assert await handler._phase_reflect(sleep_stats) is True

        stored = [c.args[0] for c in heart.learn.call_args_list]
        by_content = {f.content: f for f in stored}
        assert by_content["LLM mislabeled lesson"].category == "technical"
        assert by_content["A genuine preference"].category == "preference"
        assert all(f.category != "rule" for f in stored)

    @pytest.mark.asyncio
    async def test_reflect_fallback_lessons_not_rule(self):
        """The no-structured-facts fallback stores lessons as technical
        (was hardcoded category='rule' — Tier-1 pollution fix, 2026-07-24)."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        ep1 = MagicMock()
        ep1.summary = "Episode 1 about testing"
        ep2 = MagicMock()
        ep2.summary = "Episode 2 about debugging"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.learn = AsyncMock(return_value=MagicMock())
        heart.search_facts = AsyncMock(return_value=[])

        reflection = {
            "patterns": [],
            "lessons": ["Single-session lessons should age out"],
            "connections": [],
            "gaps": [],
            "summary": "Test reflection summary",
            "facts": [],
        }
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "toolu_1", "name": "store_reflection", "input": reflection}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        assert await handler._phase_reflect(sleep_stats) is True

        stored = [c.args[0] for c in heart.learn.call_args_list]
        by_content = {f.content: f for f in stored}
        lesson = by_content["Single-session lessons should age out"]
        assert lesson.category == "technical"
        assert lesson.subject == "lesson_learned"
        assert all(f.category != "rule" for f in stored)

    @pytest.mark.asyncio
    async def test_reflect_handles_structured_call_failure(self):
        """If structured LLM call returns None, reflect returns True (no-op)."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        ep1 = MagicMock()
        ep1.summary = "Episode 1"
        ep2 = MagicMock()
        ep2.summary = "Episode 2"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.search_facts = AsyncMock(return_value=[])

        # API error -> None from structured call
        llm_client.call = AsyncMock(side_effect=RuntimeError("API error"))

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_reflect(sleep_stats)

        assert result is True
        assert sleep_stats["facts_created"] == 0

    @pytest.mark.asyncio
    async def test_reflect_fallback_stores_summary_when_no_facts(self):
        """When structured output has no facts, summary and lessons are stored as facts."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        ep1 = MagicMock()
        ep1.summary = "Episode about X"
        ep2 = MagicMock()
        ep2.summary = "Episode about Y"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.learn = AsyncMock(return_value=MagicMock())
        heart.search_facts = AsyncMock(return_value=[])

        reflection = {
            "patterns": ["P1"], "lessons": ["L1", "L2"],
            "connections": [], "gaps": [],
            "summary": "Day summary here",
            "facts": [],
        }
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "toolu_1", "name": "store_reflection", "input": reflection}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        await handler._phase_reflect(sleep_stats)

        # summary (1) + 2 lessons = 3 facts stored
        assert sleep_stats["facts_created"] == 3

    @pytest.mark.asyncio
    async def test_reflect_updates_prefix_still_works(self):
        """UPDATES: prefix in structured output still triggers supersession."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        ep1 = MagicMock()
        ep1.summary = "Episode 1"
        ep2 = MagicMock()
        ep2.summary = "Episode 2"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.learn = AsyncMock(return_value=MagicMock())

        existing_fact = MagicMock()
        existing_fact.id = "fact-123"
        existing_fact.subject = "old subject"
        existing_fact.category = "technical"
        existing_fact.score = 0.95
        heart.search_facts = AsyncMock(return_value=[existing_fact])
        # HD-2: UPDATES supersession now probes find_similar_facts (raw cosine).
        heart.find_similar_facts = AsyncMock(return_value=[existing_fact])
        heart.supersede_fact = AsyncMock()

        reflection = {
            "patterns": [], "lessons": [], "connections": [], "gaps": [],
            "summary": "Updated knowledge",
            "facts": [
                {"subject": "UPDATES: old fact content", "content": "New updated content", "category": "technical"}
            ],
        }
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "toolu_1", "name": "store_reflection", "input": reflection}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        await handler._phase_reflect(sleep_stats)

        heart.supersede_fact.assert_called_once()

    @pytest.mark.asyncio
    async def test_reflect_zero_results_logs_warning(self, caplog):
        """0 stored facts from a non-empty reflection should log WARNING, not INFO."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        ep1 = MagicMock()
        ep1.summary = "Episode 1"
        ep2 = MagicMock()
        ep2.summary = "Episode 2"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.search_facts = AsyncMock(return_value=[])

        # All facts rejected by admission control
        from nous.heart.schemas import FactRejected
        heart.learn = AsyncMock(return_value=FactRejected(
            content="y", composite_score=0.1, threshold=0.5,
            scores={"novelty": 0.1}, explanation="below threshold",
        ))

        reflection = {
            "patterns": ["P1", "P2"], "lessons": ["L1"],
            "connections": [], "gaps": [],
            "summary": "Good day",
            "facts": [{"subject": "x", "content": "y", "category": "concept"}],
        }
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "toolu_1", "name": "store_reflection", "input": reflection}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        with caplog.at_level(logging.WARNING, logger="nous.handlers.sleep_handler"):
            await handler._phase_reflect(sleep_stats)

        assert any("0 facts stored" in r.message and r.levelno == logging.WARNING for r in caplog.records)


# ===========================================================================
# TestStructuredContradictionResolution (Issue #233)
# ===========================================================================


class TestStructuredContradictionResolution:
    """Issue #233: _phase_resolve_contradictions uses tool_use structured output."""

    @pytest.mark.asyncio
    async def test_contradiction_uses_structured_call(self):
        """Contradiction resolution should use call_background_llm_structured."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        heart.find_contradiction_candidates = AsyncMock(return_value=[
            {
                "fact1_id": "f1", "fact2_id": "f2",
                "content1": "Python is slow", "content2": "Python is fast",
                "date1": "2026-01-01", "date2": "2026-02-01",
                "subject": "python", "category": "technical",
            }
        ])
        heart.deactivate_fact = AsyncMock()
        # AC-4: _apply_supersede now delegates to heart.facts.apply_supersession.
        # Set up the session CM so _apply_supersede can open it, then mock the primitive.
        _sess = AsyncMock()
        _sess.__aenter__ = AsyncMock(return_value=_sess)
        _sess.__aexit__ = AsyncMock(return_value=False)
        _sess.commit = AsyncMock()
        heart.db = MagicMock()
        heart.db.session = MagicMock(return_value=_sess)
        heart.facts = MagicMock()
        heart.facts.apply_supersession = AsyncMock(return_value=True)
        heart.facts.current_pair = AsyncMock()  # the pair is still current

        resolution = {"action": "SUPERSEDE_A", "confidence": 0.9, "reason": "Newer info"}
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "toolu_1", "name": "resolve_contradiction", "input": resolution}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_resolve_contradictions(sleep_stats)

        assert result is True
        assert sleep_stats["contradictions_resolved"] == 1
        # AC-4: _apply_supersede delegates to the shared primitive — verify it's
        # called with the right (winner, loser, session) args and commit follows.
        heart.facts.apply_supersession.assert_awaited_once_with("f2", "f1", _sess)
        _sess.commit.assert_awaited_once()

        # Verify tool_choice in payload
        payload = llm_client.call.call_args[0][0]
        assert "tool_choice" in payload

    @pytest.mark.asyncio
    async def test_contradiction_structured_failure_skips_pair(self):
        """If structured call returns None for a pair, skip it gracefully."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        heart.find_contradiction_candidates = AsyncMock(return_value=[
            {
                "fact1_id": "f1", "fact2_id": "f2",
                "content1": "A", "content2": "B",
                "date1": "2026-01-01", "date2": "2026-02-01",
            }
        ])

        llm_client.call = AsyncMock(side_effect=RuntimeError("API error"))

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_resolve_contradictions(sleep_stats)

        assert result is True
        assert sleep_stats.get("contradictions_resolved", 0) == 0

    @pytest.mark.asyncio
    async def test_low_conf_merge_without_content_sets_both_flags(self):
        """Codex P2 follow-up to #396: a verdict that hits BOTH the
        confidence floor (<0.7) AND missing merged_content must set
        BOTH flags. The pre-fix logic mutated `action` to KEEP_BOTH on
        the floor check first, then the missing-content check failed
        because action was no longer MERGE.
        """
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        captured_events: list[tuple[str, dict]] = []

        async def capture_emit(event_type, data, **kwargs):
            captured_events.append((event_type, data))

        brain.emit_event = capture_emit

        heart.find_contradiction_candidates = AsyncMock(return_value=[
            {
                "fact1_id": "f1", "fact2_id": "f2",
                "content1": "X", "content2": "Y",
                "date1": "2026-01-01", "date2": "2026-02-01",
                "subject": "s", "category": "c",
            }
        ])
        heart.deactivate_fact = AsyncMock()
        heart.learn = AsyncMock()

        # Both: low confidence (0.5 < 0.7) AND missing merged_content.
        resolution = {
            "action": "MERGE", "confidence": 0.5,
            "reason": "Both apply but unsure",
            # merged_content omitted
        }
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "x", "name": "resolve_contradiction",
             "input": resolution}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0,
                       "censors_retired": 0}
        await handler._phase_resolve_contradictions(sleep_stats)
        import asyncio as _aio
        await _aio.sleep(0)

        assert captured_events
        _, data = captured_events[0]
        assert data["downgraded_by_floor"] is True, (
            "0.5 < 0.7 floor — must be flagged"
        )
        assert data["downgraded_due_to_missing_content"] is True, (
            "MERGE without merged_content — must be flagged regardless of "
            "the floor downgrade order"
        )
        assert data["raw_action"] == "MERGE"
        assert data["applied_action"] == "KEEP_BOTH"

    @pytest.mark.asyncio
    async def test_persistence_flags_distinguish_downgrade_reasons(self):
        """Codex P2 follow-up to #393: `downgraded_by_floor` must reflect
        confidence-floor downgrades only; missing-merged_content gets its
        own `downgraded_due_to_missing_content` flag in the persistence
        event so eval queries can disambiguate the two."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        captured_events: list[tuple[str, dict]] = []

        async def capture_emit(event_type, data, **kwargs):
            captured_events.append((event_type, data))

        brain.emit_event = capture_emit

        heart.find_contradiction_candidates = AsyncMock(return_value=[
            {
                "fact1_id": "fA", "fact2_id": "fB",
                "content1": "Pi=3.14", "content2": "Pi=4",
                "date1": "2026-01-01", "date2": "2026-02-01",
                "subject": "math", "category": "concept",
            }
        ])
        heart.deactivate_fact = AsyncMock()
        heart.learn = AsyncMock()

        # MERGE without merged_content; confidence is HIGH (above 0.7) so
        # the floor doesn't fire. Only the missing-content flag should set.
        resolution = {
            "action": "MERGE", "confidence": 0.92,
            "reason": "Both partial truths",
            # merged_content omitted
        }
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "x", "name": "resolve_contradiction",
             "input": resolution}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0,
                       "censors_retired": 0}
        await handler._phase_resolve_contradictions(sleep_stats)
        # Drain pending fire-and-forget tasks
        import asyncio as _aio
        await _aio.sleep(0)

        assert captured_events, "no F031 event emitted"
        _, data = captured_events[0]
        assert data["downgraded_by_floor"] is False, (
            "confidence was 0.92 — floor didn't fire"
        )
        assert data["downgraded_due_to_missing_content"] is True, (
            "MERGE without merged_content should set the missing-content flag"
        )
        assert data["applied_action"] == "KEEP_BOTH"
        assert data["raw_action"] == "MERGE"

    def test_f031_merge_preserves_supersede_chain(self):
        """Codex finding on PR #411: F031 MERGE used to discard the
        heart.learn() result and call deactivate_fact() on both
        originals — leaving them active=False with NO superseded_by
        link. That orphaned every successful MERGE's source facts
        (chain broken, recoverable only via manual SQL).

        The fix mirrors F027's pattern: capture merged_detail.id and
        set superseded_by AND active=False atomically in a single
        session. Pin that contract via source inspection so a future
        PR can't accidentally re-introduce the bare deactivate_fact
        pattern.
        """
        import inspect

        from nous.handlers.sleep_handler import SleepHandler

        src = inspect.getsource(SleepHandler._phase_resolve_contradictions)

        # Find the MERGE branch (between `elif action == "MERGE":` and
        # the next elif).
        merge_start = src.index('elif action == "MERGE":')
        merge_end = src.index('elif action == "REMOVE_A":', merge_start)
        merge_branch = src[merge_start:merge_end]

        # Must capture the learn() result.
        assert "merged_detail" in merge_branch, (
            "F031 MERGE must capture heart.learn() return value to use "
            "its ID for the supersede link"
        )
        # Must set superseded_by on the originals (not just deactivate).
        assert "superseded_by" in merge_branch, (
            "F031 MERGE must set superseded_by on the originals to "
            "preserve the supersede chain — Codex P1 on PR #411"
        )
        # Must NOT use the bare deactivate_fact pattern that orphans.
        assert "deactivate_fact(fact1_id)" not in merge_branch, (
            "F031 MERGE must not bare-deactivate originals — that "
            "drops the superseded_by link and breaks recovery"
        )

    @pytest.mark.asyncio
    async def test_merge_without_content_downgrades_to_keep_both(self):
        """2026-05-01 audit: prod sleep returned MERGE without merged_content
        and silently no-op'd. New behavior: log warning and treat as
        KEEP_BOTH so the resolution is observable and counted accurately."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        heart.find_contradiction_candidates = AsyncMock(return_value=[
            {
                "fact1_id": "f1", "fact2_id": "f2",
                "content1": "Python is fast", "content2": "Python is slow",
                "date1": "2026-01-01", "date2": "2026-02-01",
                "subject": "python", "category": "technical",
            }
        ])
        heart.deactivate_fact = AsyncMock()
        heart.learn = AsyncMock()

        # Simulate the prod failure mode: action=MERGE, no merged_content
        resolution = {
            "action": "MERGE", "confidence": 0.85, "reason": "Both true at different times",
            # merged_content omitted — this is the bug we're guarding against
        }
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "toolu_x", "name": "resolve_contradiction",
             "input": resolution}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_resolve_contradictions(sleep_stats)

        assert result is True
        # MERGE→KEEP_BOTH downgrade means no facts deactivated, no merged fact created
        heart.deactivate_fact.assert_not_called()
        heart.learn.assert_not_called()
        # Counter does NOT increment for KEEP_BOTH (correct prod behavior)
        assert sleep_stats.get("contradictions_resolved", 0) == 0

    @pytest.mark.asyncio
    async def test_keep_both_does_not_write_contradicts_edge(self):
        """KEEP_BOTH must NOT write a contradicts edge yet — it also catches
        downgraded SUPERSEDE/REMOVE/MERGE verdicts, and at prod's 0.75 linking
        threshold the pair usually has a coexisting related_to edge that
        consumers still traverse. Recording the contradiction is deferred to the
        eval-gated contradiction-semantics work (item C). Pin the deferral so a
        future edit can't silently re-introduce the unguarded edge."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        heart.find_contradiction_candidates = AsyncMock(return_value=[
            {
                "fact1_id": "f1", "fact2_id": "f2",
                "content1": "Python is fast", "content2": "Python is slow",
                "date1": "2026-01-01", "date2": "2026-02-01",
                "subject": "python", "category": "technical",
            }
        ])
        heart.link_facts = AsyncMock()

        resolution = {
            "action": "KEEP_BOTH", "confidence": 0.9,
            "reason": "Both true in different contexts",
        }
        response = MagicMock()
        response.content = [
            {"type": "tool_use", "id": "toolu_x", "name": "resolve_contradiction",
             "input": resolution}
        ]
        llm_client.call = AsyncMock(return_value=response)

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_resolve_contradictions(sleep_stats)

        assert result is True
        heart.link_facts.assert_not_called()

    def test_f031_merge_persists_supersedes_edge(self):
        """2026-06-13 audit: the MERGE path set superseded_by on the originals
        but never wrote the supersedes graph edge (261 superseded_by vs 2
        edges). Pin the edge write via source inspection — the success path
        juggles a live session that the mocked harness can't exercise."""
        import inspect

        from nous.handlers.sleep_handler import SleepHandler

        src = inspect.getsource(SleepHandler._phase_resolve_contradictions)
        merge_start = src.index('elif action == "MERGE":')
        merge_end = src.index('elif action == "REMOVE_A":', merge_start)
        merge_branch = src[merge_start:merge_end]

        assert 'link_facts(' in merge_branch and '"supersedes"' in merge_branch, (
            "F031 MERGE must write the supersedes edge (link_facts(..., "
            "'supersedes', ...)) alongside superseded_by — 2026-06-13 audit"
        )

    def test_f027_cluster_consolidation_persists_supersedes_edge(self):
        """2026-06-13 audit (codex re-review): F027 cluster consolidation is a
        third supersession path that sets superseded_by without the supersedes
        edge — future cluster merges would recreate the mismatch the backfill
        repairs. Pin the edge write via source inspection."""
        import inspect

        from nous.handlers.sleep_handler import SleepHandler

        src = inspect.getsource(SleepHandler._phase_cluster_consolidation)
        assert 'link_facts(' in src and '"supersedes"' in src, (
            "F027 cluster consolidation must write the supersedes edge "
            "(link_facts(..., 'supersedes', ...)) alongside superseded_by"
        )


# ===========================================================================
# TestSleepLLMInputCaps (Task 6: configurable reflection/contradiction caps)
# ===========================================================================


class TestSleepLLMInputCaps:
    """sleep_reflection_summary_chars and sleep_contradiction_fact_chars are
    wired from Settings into the LLM prompt construction instead of being
    hardcoded literals."""

    @staticmethod
    def _extract_user_text(payload: dict) -> str:
        """Return all user-message text from a call() payload.

        The LLM client receives a payload dict with a 'messages' list.
        Each message has 'role' and 'content'; content may be a plain str
        or a list of content-block dicts (with 'type'/'text' keys).
        """
        parts: list[str] = []
        for msg in payload.get("messages", []):
            if msg.get("role") != "user":
                continue
            content = msg["content"]
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        parts.append(block.get("text", ""))
        return " ".join(parts)

    @pytest.mark.asyncio
    async def test_reflection_prompt_uses_settings_summary_chars(self):
        """episode summary is sliced to sleep_reflection_summary_chars, not the
        old hardcoded 200."""
        captured_texts: list[str] = []

        def _capture_call(payload):
            captured_texts.append(self._extract_user_text(payload))
            response = MagicMock()
            response.content = [
                {
                    "type": "tool_use",
                    "id": "toolu_mock",
                    "name": "store_reflection",
                    "input": {
                        "patterns": [],
                        "lessons": [],
                        "connections": [],
                        "gaps": [],
                        "summary": "ok",
                        "facts": [],
                    },
                }
            ]
            return response

        settings = _mock_settings(sleep_reflection_summary_chars=400)
        handler, _, heart, _, llm_client = _make_sleep_handler(settings=settings)
        llm_client.call = AsyncMock(side_effect=_capture_call)

        ep1 = MagicMock()
        ep1.summary = "x" * 600  # 600 chars — only 400 should reach the prompt
        ep2 = MagicMock()
        ep2.summary = "y" * 600
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.search_facts = AsyncMock(return_value=[])

        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        result = await handler._phase_reflect(sleep_stats)

        assert result is True
        assert captured_texts, "LLM call must have been made"
        prompt_text = captured_texts[0]
        # The prompt must contain exactly 400 x's (not 200 and not 600)
        assert "x" * 400 in prompt_text
        assert "x" * 401 not in prompt_text

    @pytest.mark.asyncio
    async def test_contradiction_prompt_uses_settings_fact_chars(self):
        """Both facts in a contradiction pair are sliced to
        sleep_contradiction_fact_chars, not the old hardcoded 500."""
        captured_texts: list[str] = []

        def _capture_call(payload):
            captured_texts.append(self._extract_user_text(payload))
            response = MagicMock()
            response.content = [
                {
                    "type": "tool_use",
                    "id": "toolu_mock",
                    "name": "resolve_contradiction",
                    "input": {
                        "action": "KEEP_BOTH",
                        "confidence": 0.9,
                        "reason": "different contexts",
                        "winner_id": None,
                        "loser_id": None,
                        "merged_content": None,
                    },
                }
            ]
            return response

        settings = _mock_settings(sleep_contradiction_fact_chars=1000)
        handler, _, heart, _, llm_client = _make_sleep_handler(settings=settings)
        llm_client.call = AsyncMock(side_effect=_capture_call)

        # Build a candidate pair where each fact is 1200 chars — only 1000 should appear
        long_content_a = "a" * 1200
        long_content_b = "b" * 1200
        pair = {
            "fact1_id": "id-1",
            "fact2_id": "id-2",
            "content1": long_content_a,
            "content2": long_content_b,
            "date1": "2024-01-01",
            "date2": "2024-01-02",
        }
        heart.find_contradiction_candidates = AsyncMock(return_value=[pair])

        sleep_stats = {
            "facts_created": 0,
            "procedures_created": 0,
            "censors_retired": 0,
            "contradictions_found": 0,
            "contradictions_resolved": 0,
        }
        result = await handler._phase_resolve_contradictions(sleep_stats)

        assert result is True
        assert captured_texts, "LLM call must have been made"
        prompt_text = captured_texts[0]
        # fact_a: 1000 a's in prompt, not 1200
        assert "a" * 1000 in prompt_text
        assert "a" * 1001 not in prompt_text
        # fact_b: 1000 b's in prompt, not 1200
        assert "b" * 1000 in prompt_text
        assert "b" * 1001 not in prompt_text

    @pytest.mark.asyncio
    async def test_reflect_updates_prefix_category_normalized(self):
        """codex r1: the rule→technical normalization happens BEFORE the
        UPDATES: branch, so _handle_updates_prefix never sees a drifted
        'rule' category."""
        handler, brain, heart, bus, llm_client = _make_sleep_handler()

        ep1 = MagicMock()
        ep1.summary = "Episode 1 about testing"
        ep2 = MagicMock()
        ep2.summary = "Episode 2 about debugging"
        heart.list_episodes = AsyncMock(return_value=[ep1, ep2])
        heart.learn = AsyncMock(return_value=MagicMock())
        heart.search_facts = AsyncMock(return_value=[])
        handler._handle_updates_prefix = AsyncMock(return_value=True)

        reflection = {
            "patterns": [],
            "lessons": [],
            "connections": [],
            "gaps": [],
            "summary": "Test reflection summary",
            "facts": [
                {"subject": "UPDATES: old lesson", "content": "Updated lesson text", "category": "rule"},
            ],
        }
        sleep_stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        with patch(
            "nous.handlers.sleep_handler.call_background_llm_structured", AsyncMock(return_value=reflection)
        ):
            assert await handler._phase_reflect(sleep_stats) is True

        handler._handle_updates_prefix.assert_awaited_once()
        passed_fact = handler._handle_updates_prefix.await_args.args[1]
        assert passed_fact["category"] == "technical"


# ===========================================================================
# TestRunPhaseRecordsErrorOnFalse
# ===========================================================================


class TestRunPhaseRecordsErrorOnFalse:
    """_run_phase must call recorder.error() (not finish()) when the phase returns False.

    Mutation evidence: if _run_phase always calls recorder.finish(run_id) regardless
    of the result, the recorder.error call count will be 0 for a False-returning phase.
    After the fix, a phase that returns False produces an 'error' row, so the
    consecutive-error detector in ProcessFaultCheck can fire.
    """

    @pytest.mark.asyncio
    async def test_false_result_calls_recorder_error_not_finish(self):
        """_run_phase must record error (not finish) when phase returns False."""
        from nous.handlers.sleep_handler import SleepHandler
        from unittest.mock import AsyncMock, MagicMock

        handler, brain, heart, bus, _ = _make_sleep_handler()

        recorder = AsyncMock()
        recorder.start = AsyncMock(return_value=42)
        recorder.finish = AsyncMock()
        recorder.error = AsyncMock()
        handler._recorder = recorder

        async def failing_phase():
            return False

        result = await handler._run_phase("review", failing_phase)

        assert result is False
        recorder.error.assert_called_once()
        error_call_args = recorder.error.call_args
        assert error_call_args[0][0] == 42  # run_id
        assert "False" in error_call_args[0][1]  # error message mentions False
        # finish must NOT be called for a False result
        recorder.finish.assert_not_called()

    @pytest.mark.asyncio
    async def test_true_result_calls_recorder_finish_not_error(self):
        """_run_phase must record finish (not error) when phase returns True."""
        handler, brain, heart, bus, _ = _make_sleep_handler()

        recorder = AsyncMock()
        recorder.start = AsyncMock(return_value=99)
        recorder.finish = AsyncMock()
        recorder.error = AsyncMock()
        handler._recorder = recorder

        async def succeeding_phase():
            return True

        result = await handler._run_phase("review", succeeding_phase)

        assert result is True
        recorder.finish.assert_called_once_with(99)
        recorder.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_stale_scan_wrapper_calls_error_on_false(self):
        """The stale_scan-specific wrapper must also record error when phase returns False.

        Mutation evidence: if the stale_scan inline wrapper calls finish()
        unconditionally, recorder.error is never called for a failed stale_scan.
        """
        from nous.handlers.sleep_handler import SleepHandler
        from unittest.mock import AsyncMock, MagicMock, patch

        handler, brain, heart, bus, _ = _make_sleep_handler()

        recorder = AsyncMock()
        recorder.start = AsyncMock(return_value=77)
        recorder.finish = AsyncMock()
        recorder.error = AsyncMock()
        handler._recorder = recorder

        # Make _phase_stale_scan return False (simulates a DB error caught internally)
        handler._phase_stale_scan = AsyncMock(return_value=False)

        # Drive _run_sleep enough to hit the stale_scan branch
        # by patching all other phases to skip quickly
        handler._phase_review_decisions = AsyncMock(return_value=True)
        handler._phase_prune = AsyncMock(return_value=True)
        handler._phase_compress = AsyncMock(return_value=True)
        handler._phase_reflect = AsyncMock(return_value=True)
        handler._phase_generalize = AsyncMock(return_value=True)
        handler._phase_cluster_consolidation = AsyncMock(return_value=True)
        handler._phase_relink_open_episodes = AsyncMock(return_value=True)
        handler._phase_graph_densification = AsyncMock(return_value=True)
        handler._phase_prune_dead_edges = AsyncMock(return_value=True)
        handler._phase_sweep_key_conflicts = AsyncMock(return_value=True)

        # Patch _run_phase to bypass other phases' recorder calls
        # but let the stale_scan inline block run naturally
        original_run_phase = handler._run_phase

        async def selective_run_phase(name, factory):
            if name == "stale_scan":
                return await original_run_phase(name, factory)
            # for other phases, use recorder but don't let them interfere
            return await factory()

        handler._run_phase = selective_run_phase

        from nous.events import Event
        event = Event(type="sleep_started", agent_id="test-agent", data={}, session_id="s1")
        await handler._run_sleep(event)

        # error must have been called with the stale_scan run_id (77)
        error_calls = [c for c in recorder.error.call_args_list if c[0][0] == 77]
        finish_calls = [c for c in recorder.finish.call_args_list if c[0][0] == 77]
        assert error_calls, "recorder.error must be called for stale_scan returning False"
        assert not finish_calls, "recorder.finish must NOT be called for stale_scan returning False"


class TestJobLessonsPhase:
    """The optional job lesson phase: a no-op without a learner, audited through procedures_created."""

    @pytest.mark.asyncio
    async def test_no_job_lessons_learner_is_a_no_op_true(self):
        handler, *_ = _make_sleep_handler()
        handler._job_lessons = None
        stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        assert await handler._phase_job_lessons(stats) is True
        assert stats == {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}

    @pytest.mark.asyncio
    async def test_the_phase_sums_learned_into_procedures_created_and_nests_the_counts(self):
        handler, *_ = _make_sleep_handler()
        handler._job_lessons = AsyncMock()
        handler._job_lessons.run_sleep = AsyncMock(
            return_value={
                "learned": 2,
                "covered": 1,
                "no_entry": 0,
                "gate_rejected": 0,
                "llm_failed": 0,
                "retired": 1,
                "kept": 0,
            }
        )
        stats = {"facts_created": 0, "procedures_created": 1, "censors_retired": 0}
        assert await handler._phase_job_lessons(stats) is True
        assert stats["procedures_created"] == 3 and stats["job_lessons"]["retired"] == 1
        ints = {k for k, v in stats.items() if isinstance(v, int)}
        assert ints == {"facts_created", "procedures_created", "censors_retired"}

    @pytest.mark.asyncio
    async def test_a_failing_learner_returns_false_and_leaves_the_counts(self):
        handler, *_ = _make_sleep_handler()
        handler._job_lessons = AsyncMock()
        handler._job_lessons.run_sleep = AsyncMock(side_effect=RuntimeError("boom"))
        stats = {"facts_created": 0, "procedures_created": 4, "censors_retired": 0}
        assert await handler._phase_job_lessons(stats) is False
        assert stats["procedures_created"] == 4 and "job_lessons" not in stats

    @pytest.mark.asyncio
    async def test_the_phase_runs_right_after_generalize_only_when_configured(self):
        for learner, expected in ((AsyncMock(), True), (None, False)):
            handler, brain, heart, bus, _ = _make_sleep_handler()
            for name in (
                "review_decisions",
                "prune",
                "compress",
                "reflect",
                "resolve_contradictions",
                "sweep_key_conflicts",
                "graph_densification",
                "recover_abandoned_episodes",
                "generalize",
                "evolve_rubric",
                "prune_hub_snapshots",
            ):
                setattr(handler, f"_phase_{name}", AsyncMock(return_value=True))
            handler._job_lessons = learner
            if learner is not None:
                learner.run_sleep = AsyncMock(return_value={"learned": 0})
            await handler._run_sleep(_make_event("sleep_started"))
            done = bus.emit.call_args[0][0].data["phases_completed"]
            assert ("job_lessons" in done) is expected
            if expected:
                assert done.index("job_lessons") == done.index("generalize") + 1


_FIX_KEYS = ("started", "start_failed", "applied", "refused", "kept", "closed", "stopped", "waiting", "skipped")
_ALL_OTHER_PHASES = (
    "review_decisions",
    "prune",
    "compress",
    "reflect",
    "resolve_contradictions",
    "sweep_key_conflicts",
    "graph_densification",
    "recover_abandoned_episodes",
    "generalize",
    "evolve_rubric",
    "prune_hub_snapshots",
)


class TestJobFixesPhase:
    """The job fixes phase: a plain phase after the job lessons, with nested counts."""

    @pytest.mark.asyncio
    async def test_no_fixer_is_a_no_op_true(self):
        handler, *_ = _make_sleep_handler()
        handler._job_fixer = None
        stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        assert await handler._phase_job_fixes(stats) is True and "job_fixes" not in stats

    @pytest.mark.asyncio
    async def test_the_phase_nests_all_nine_keys_and_adds_no_top_level_int(self):
        handler, *_ = _make_sleep_handler()
        handler._job_fixer = AsyncMock()
        handler._job_fixer.run_sleep = AsyncMock(return_value={k: 1 for k in _FIX_KEYS})
        stats = {"facts_created": 0, "procedures_created": 0, "censors_retired": 0}
        assert await handler._phase_job_fixes(stats) is True
        assert stats["job_fixes"] == {k: 1 for k in _FIX_KEYS}
        assert {k for k, v in stats.items() if isinstance(v, int)} == {
            "facts_created",
            "procedures_created",
            "censors_retired",
        }

    @pytest.mark.asyncio
    async def test_a_raising_fixer_returns_false(self):
        handler, *_ = _make_sleep_handler()
        handler._job_fixer = AsyncMock()
        handler._job_fixer.run_sleep = AsyncMock(side_effect=RuntimeError("boom"))
        stats = {"procedures_created": 0}
        assert await handler._phase_job_fixes(stats) is False
        assert "job_fixes" not in stats

    @pytest.mark.asyncio
    async def test_the_phases_run_in_order_when_both_are_configured(self):
        handler, brain, heart, bus, _ = _make_sleep_handler()
        for name in _ALL_OTHER_PHASES:
            setattr(handler, f"_phase_{name}", AsyncMock(return_value=True))
        handler._job_lessons = AsyncMock()
        handler._job_lessons.run_sleep = AsyncMock(return_value={"learned": 0})
        handler._job_fixer = AsyncMock()
        handler._job_fixer.run_sleep = AsyncMock(return_value={})
        await handler._run_sleep(_make_event("sleep_started"))
        done = bus.emit.call_args[0][0].data["phases_completed"]
        assert done.index("job_lessons") == done.index("generalize") + 1
        assert done.index("job_fixes") == done.index("job_lessons") + 1

    @pytest.mark.asyncio
    async def test_the_phase_is_absent_without_a_fixer(self):
        handler, brain, heart, bus, _ = _make_sleep_handler()
        for name in _ALL_OTHER_PHASES:
            setattr(handler, f"_phase_{name}", AsyncMock(return_value=True))
        handler._job_fixer = None
        await handler._run_sleep(_make_event("sleep_started"))
        assert "job_fixes" not in bus.emit.call_args[0][0].data["phases_completed"]


# ===========================================================================
# K-12: reflection reads only the episodes inside its window
# ===========================================================================


class TestReflectionWindow:
    @pytest.mark.postgres_only
    async def test_episodes_older_than_the_window_are_not_reflected_on(self, heart, monkeypatch):
        from nous.handlers.sleep_handler import SleepHandler
        from nous.storage.models import Episode

        agent_id = f"test-k12-{uuid4()}"
        original = heart.episodes.agent_id
        heart.episodes.agent_id = agent_id
        now = datetime.now(UTC)
        try:
            async with heart.db.session() as s:
                for hours_ago in (30, 30, 30, 30, 2):
                    started = now - timedelta(hours=hours_ago)
                    s.add(
                        Episode(
                            agent_id=agent_id,
                            summary=f"An episode that started {hours_ago} hours ago.",
                            started_at=started,
                            ended_at=started + timedelta(minutes=30),
                            outcome="success",
                        )
                    )
                await s.commit()
            llm = AsyncMock(return_value=None)
            monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", llm)
            handler = SleepHandler(AsyncMock(), heart, heart.settings, MagicMock(), llm_client=MagicMock())
            handler._build_orient_context = AsyncMock(return_value="")

            assert await handler._phase_reflect({"facts_created": 0}) is True
            assert llm.await_count == 0  # one episode in the 24 h window: fewer than 2, no LLM call
        finally:
            heart.episodes.agent_id = original
            async with heart.db.session() as s:
                await s.execute(delete(Episode).where(Episode.agent_id == agent_id))
                await s.commit()

    async def test_the_prompt_names_the_window_it_read(self, monkeypatch):
        handler, brain, heart, bus, _ = _make_sleep_handler(settings=_mock_settings(sleep_reflection_hours=6))
        heart.list_episodes = AsyncMock(return_value=[MagicMock(summary="One"), MagicMock(summary="Two")])
        handler._build_orient_context = AsyncMock(return_value="")
        llm = AsyncMock(return_value=None)
        monkeypatch.setattr("nous.handlers.sleep_handler.call_background_llm_structured", llm)

        await handler._phase_reflect({"facts_created": 0})

        heart.list_episodes.assert_awaited_once_with(limit=10, hours=6)
        assert "episode summaries from the past 6 hours" in llm.call_args.kwargs["user_message"]


# ===========================================================================
# K-15: a sleep run starts once (hygiene: the bus awaits each dispatch, so two
# sleep_started events cannot interleave through it today)
# ===========================================================================


class TestSleepStartsOnce:
    async def test_two_back_to_back_handle_calls_start_one_run(self):
        handler, *_ = _make_sleep_handler()
        runs: list[Event] = []
        release = asyncio.Event()

        async def run_sleep(event):
            runs.append(event)
            await release.wait()

        handler._run_sleep = run_sleep
        await handler.handle(_make_event("sleep_started"))
        await handler.handle(_make_event("sleep_started"))
        await asyncio.sleep(0)

        assert len(runs) == 1
        release.set()
        await handler._sleep_task

    async def test_a_run_cancelled_before_its_body_releases_the_flag(self):
        handler, *_ = _make_sleep_handler()
        await handler.handle(_make_event("sleep_started"))
        task = handler._sleep_task
        assert handler.is_sleeping is True  # claimed before the task's first step

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)  # the done-callback runs on the next loop pass

        assert handler.is_sleeping is False
        assert handler._sleep_task is None

    async def test_a_wake_before_the_runs_first_step_is_kept(self):
        handler, brain, heart, bus, _ = _make_sleep_handler()
        for name in _ALL_OTHER_PHASES:
            setattr(handler, f"_phase_{name}", AsyncMock(return_value=True))
        await handler.handle(_make_event("sleep_started"))
        await handler._on_wake(_make_event("message_received"))

        await handler._sleep_task

        assert bus.emit.call_args[0][0].data["interrupted"] is True
        handler._phase_review_decisions.assert_not_awaited()

    async def test_a_finished_runs_late_callback_leaves_a_newer_run_alone(self):
        handler, *_ = _make_sleep_handler()
        release = asyncio.Event()

        async def run_sleep(event):
            await release.wait()

        handler._run_sleep = run_sleep
        await handler.handle(_make_event("sleep_started"))
        old = handler._sleep_task
        handler._sleeping, handler._sleep_task = False, None  # what _run_sleep's finally does
        await handler.handle(_make_event("sleep_started"))
        new = handler._sleep_task

        handler._on_sleep_task_done(old)

        assert handler.is_sleeping is True
        assert handler._sleep_task is new
        release.set()
        await asyncio.gather(old, new)
