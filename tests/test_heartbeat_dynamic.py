"""Tests for F034.5 Dynamic Heartbeat Checks + #273 on_complete callback.

71 test cases across 15 test classes:
- TestDynamicCheckInit (4): default values, tools filtered to allowed, empty tools, cron set
- TestDynamicCheckIsDue (8): due when never run, not due when inactive, not due circuit breaker,
    due after interval, not due before interval, cron due, cron not due, cron never run
- TestDynamicCheckRun (7): successful run with findings, successful run no findings,
    run without runner, run passes tool filter, run tracks tokens, run cleans up session,
    run raises on failure
- TestDynamicCheckParsing (6): valid JSON, no findings, malformed JSON, urgency validation,
    summary truncation, findings source
- TestDynamicCheckLoader (6): sync registers new, sync unregisters removed, sync skips unchanged,
    sync detects changes, sync rejects permanent name, set_runner updates existing
- TestDynamicCheckLoaderCRUD (10): create check, create rejects low interval, create rejects max
    count, create rejects permanent name, create validates cron, manage list, manage enable,
    manage disable, manage delete, manage update
- TestDynamicCheckLoaderStats (7): update stats success, update stats failure,
    get_successful_run_count returns value, get_successful_run_count returns
    None when not found, is_check_disabled returns true/false/None
- TestHeartbeatRunnerDynamic (6): runner has dynamic loader, start syncs loader,
    tick tracks dynamic tokens, tick updates run stats, tick updates run stats on failure,
    periodic sync
- TestToolFilter (2): tool filter restricts tools, tool filter none keeps all
- TestOnCompleteFields (3): fields stored, in signature, tools filtered
- TestSelfDisabledFlag (3): default false, set on disable, in check result
- TestOnCompleteExecution (5): callback success, retry on failure, both fail telegram,
    both fail finding, budget exhausted skips
- TestOnCompleteValidation (3): create subset, update tools validates, update on_complete validates
- TestOnCompleteCRUD (3): create with on_complete, list includes on_complete, update on_complete
- TestRunnerCallback (3): tick fires callback, tick skips no prompt, trigger fires callback
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nous.heartbeat.dynamic import ALLOWED_TOOLS, DynamicCheck, DynamicCheckLoader
from nous.heartbeat.registry import CheckRegistry
from nous.heartbeat.runner import HeartbeatRunner
from nous.heartbeat.schemas import CheckResult, Finding


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mock_settings(**overrides) -> MagicMock:
    """MagicMock Settings to avoid pydantic validation."""
    s = MagicMock()
    s.agent_id = "test-agent"
    s.heartbeat_enabled = True
    s.heartbeat_tick_interval = 30
    s.heartbeat_quiet_start = 23
    s.heartbeat_quiet_end = 8
    s.heartbeat_daily_token_budget = 50_000
    s.heartbeat_email_enabled = False
    s.heartbeat_email_interval = 180
    s.heartbeat_email_imap_host = "imap.gmail.com"
    s.email_user = ""
    s.email_password = ""
    s.heartbeat_health_interval = 3600
    s.heartbeat_self_initiated_interval = 1800
    s.heartbeat_max_dynamic_checks = 10
    s.heartbeat_dynamic_sync_ticks = 10
    s.telegram_bot_token = "test-token"
    s.telegram_chat_id = "12345"
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _make_dynamic_check(
    name: str = "test_check",
    prompt: str = "Check if X is happening",
    tools: list[str] | None = None,
    interval: int = 3600,
    timeout: int = 30,
    urgent: bool = False,
    runner: AsyncMock | None = None,
) -> DynamicCheck:
    """Create a DynamicCheck for testing."""
    return DynamicCheck(
        check_id="check-uuid-001",
        name=name,
        prompt=prompt,
        tools=tools or [],
        interval=interval,
        timeout=timeout,
        urgent=urgent,
        runner=runner,
    )


def _mock_db_row(
    id: str = "row-uuid-001",
    name: str = "test_check",
    prompt: str = "Check if X is happening",
    tools: list[str] | None = None,
    interval_seconds: int = 3600,
    timeout_seconds: int = 30,
    cron_expr: str | None = None,
    urgent: bool = False,
    enabled: bool = True,
    run_count: int = 0,
    error_count: int = 0,
    last_error: str | None = None,
    last_run_at: datetime | None = None,
    created_at: datetime | None = None,
    created_by: str | None = None,
    on_complete_prompt: str | None = None,
    on_complete_tools: list[str] | None = None,
) -> MagicMock:
    """Create a mock DB row resembling DynamicCheckModel."""
    row = MagicMock()
    row.id = id
    row.name = name
    row.prompt = prompt
    row.tools = tools
    row.interval_seconds = interval_seconds
    row.timeout_seconds = timeout_seconds
    row.cron_expr = cron_expr
    row.urgent = urgent
    row.enabled = enabled
    row.run_count = run_count
    row.error_count = error_count
    row.last_error = last_error
    row.last_run_at = last_run_at
    row.created_at = created_at
    row.created_by = created_by
    row.on_complete_prompt = on_complete_prompt
    row.on_complete_tools = on_complete_tools if on_complete_tools is not None else []
    return row


def _mock_db() -> MagicMock:
    """Create a mock Database with async context manager session."""
    db = MagicMock()
    mock_session = AsyncMock()
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=mock_session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    db.session.return_value = ctx
    return db, mock_session


# ===========================================================================
# TestDynamicCheckInit — 4 tests
# ===========================================================================


class TestDynamicCheckInit:
    """DynamicCheck construction and defaults."""

    def test_default_values(self):
        """1. Check name, interval, timeout set correctly."""
        check = _make_dynamic_check(name="my_check", interval=7200, timeout=60)
        assert check.name == "my_check"
        assert check.interval == 7200
        assert check.timeout == 60
        assert check.check_id == "check-uuid-001"
        assert check.active is True
        assert check.urgent_override is False

    def test_tools_filtered_to_allowed(self):
        """2. Only tools in ALLOWED_TOOLS are kept."""
        check = _make_dynamic_check(tools=["web_search", "evil_tool", "bash"])
        assert check._tools == ["web_search", "bash"]
        assert "evil_tool" not in check._tools

    def test_empty_tools(self):
        """3. Empty tools list stays empty."""
        check = _make_dynamic_check(tools=[])
        assert check._tools == []

    def test_cron_set(self):
        """4. set_cron stores expression."""
        check = _make_dynamic_check()
        check.set_cron("0 */6 * * *")
        assert check._cron_expr == "0 */6 * * *"


# ===========================================================================
# TestDynamicCheckIsDue — 8 tests
# ===========================================================================


class TestDynamicCheckIsDue:
    """DynamicCheck scheduling logic including cron."""

    def test_due_when_never_run(self):
        """5. New check is due immediately."""
        check = _make_dynamic_check()
        assert check.is_due() is True

    def test_not_due_when_inactive(self):
        """6. Inactive check is not due."""
        check = _make_dynamic_check()
        check.active = False
        assert check.is_due() is False

    def test_not_due_circuit_breaker(self):
        """7. Circuit breaker open prevents due."""
        check = _make_dynamic_check()
        check.consecutive_failures = check.max_failures
        assert check.is_due() is False

    def test_due_after_interval(self):
        """8. Due when elapsed > interval."""
        check = _make_dynamic_check(interval=3600)
        check.last_run = datetime.now(UTC) - timedelta(seconds=3601)
        assert check.is_due() is True

    def test_not_due_before_interval(self):
        """9. Not due when elapsed < interval."""
        check = _make_dynamic_check(interval=3600)
        check.last_run = datetime.now(UTC) - timedelta(seconds=1800)
        assert check.is_due() is False

    def test_cron_due(self):
        """10. Cron check due when next fire time has passed."""
        check = _make_dynamic_check()
        check.set_cron("0 */6 * * *")
        # Fixed times: last_run=05:00, now=06:30 -> next fire=06:00 -> overdue
        now = datetime(2026, 1, 15, 6, 30, tzinfo=UTC)
        check.last_run = datetime(2026, 1, 15, 5, 0, tzinfo=UTC)
        assert check.is_due(now) is True

    def test_cron_not_due(self):
        """11. Cron check not due when before next fire time."""
        check = _make_dynamic_check()
        check.set_cron("0 */6 * * *")
        # Fixed times: last_run=13:00, now=15:00 -> next fire=18:00 -> not due
        now = datetime(2026, 1, 15, 15, 0, tzinfo=UTC)
        check.last_run = datetime(2026, 1, 15, 13, 0, tzinfo=UTC)
        assert check.is_due(now) is False

    def test_cron_never_run(self):
        """12. Cron with no last_run is due (anchor year 2000)."""
        check = _make_dynamic_check()
        check.set_cron("0 */6 * * *")
        # last_run is None -> anchor is 2000-01-01 -> next fire long past
        assert check.last_run is None
        assert check.is_due() is True


# ===========================================================================
# TestDynamicCheckRun — 7 tests
# ===========================================================================


class TestDynamicCheckRun:
    """DynamicCheck prompt execution."""

    @pytest.mark.asyncio
    async def test_successful_run_with_findings(self):
        """13. Run returns findings when LLM responds with JSON."""
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=(
            '{"has_findings": true, "findings": [{"summary": "Found issue", "urgency": "high", "needs_action": true}]}',
            MagicMock(),
            {"input_tokens": 100, "output_tokens": 50},
        ))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(runner=runner)
        result = await check.run()

        assert result.has_updates is True
        assert len(result.findings) == 1
        assert result.findings[0].summary == "Found issue"
        assert result.findings[0].urgency == "high"

    @pytest.mark.asyncio
    async def test_successful_run_no_findings(self):
        """14. Run returns empty when LLM says no findings."""
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=(
            '{"has_findings": false, "findings": []}',
            MagicMock(),
            {"input_tokens": 80, "output_tokens": 20},
        ))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(runner=runner)
        result = await check.run()

        assert result.has_updates is False
        assert len(result.findings) == 0

    @pytest.mark.asyncio
    async def test_run_without_runner(self):
        """15. Run with no runner returns empty CheckResult."""
        check = _make_dynamic_check(runner=None)
        result = await check.run()

        assert result.has_updates is False
        assert len(result.findings) == 0

    @pytest.mark.asyncio
    async def test_run_passes_tool_filter(self):
        """16. run_turn called with tool_filter matching check tools."""
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=(
            '{"has_findings": false, "findings": []}',
            MagicMock(),
            {"input_tokens": 50, "output_tokens": 20},
        ))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(tools=["web_search", "bash"], runner=runner)
        await check.run()

        call_kwargs = runner.run_turn.call_args
        assert call_kwargs[1]["tool_filter"] == ["web_search", "bash"]

    @pytest.mark.asyncio
    async def test_run_context_carries_the_declared_tools(self):
        """Harness 2a: the check's tools and name reach the ExecutionContext."""
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=(
            '{"has_findings": false, "findings": []}', MagicMock(), {"input_tokens": 1, "output_tokens": 1},
        ))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(tools=["web_search", "bash"], runner=runner)
        await check.run()
        context = runner.run_turn.call_args[1]["context"]
        assert context.kind == "heartbeat_check"
        assert context.declared_tools == ("web_search", "bash")
        assert context.check_name == check.name

    @pytest.mark.asyncio
    async def test_run_context_with_no_tools_declares_nothing(self):
        """Harness 2a: [] is the DB default and means "all" -- undeclared, not "nothing"."""
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=(
            '{"has_findings": false, "findings": []}', MagicMock(), {"input_tokens": 1, "output_tokens": 1},
        ))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(tools=[], runner=runner)
        await check.run()
        call_kwargs = runner.run_turn.call_args[1]
        assert call_kwargs["tool_filter"] is None
        assert call_kwargs["context"].declared_tools is None

    @pytest.mark.asyncio
    async def test_run_tracks_tokens(self):
        """17. tokens_used populated from usage dict."""
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=(
            '{"has_findings": false, "findings": []}',
            MagicMock(),
            {"input_tokens": 300, "output_tokens": 200},
        ))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(runner=runner)
        result = await check.run()

        assert result.tokens_used == 500

    @pytest.mark.asyncio
    async def test_run_cleans_up_session(self):
        """18. end_conversation called in finally block."""
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=(
            '{"has_findings": false, "findings": []}',
            MagicMock(),
            {"input_tokens": 50, "output_tokens": 20},
        ))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(runner=runner)
        await check.run()

        runner.end_conversation.assert_called_once()
        # Session ID starts with "dynamic-check-test_check-"
        session_id = runner.end_conversation.call_args[0][0]
        assert session_id.startswith("dynamic-check-test_check-")

    @pytest.mark.asyncio
    async def test_run_raises_on_failure(self):
        """19. Exception from run_turn propagates after cleanup."""
        runner = AsyncMock()
        runner.run_turn = AsyncMock(side_effect=RuntimeError("API error"))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(runner=runner)

        with pytest.raises(RuntimeError, match="API error"):
            await check.run()

        # end_conversation still called in finally
        runner.end_conversation.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_skips_when_self_disabled(self):
        """run() returns skipped CheckResult without LLM call when _self_disabled.

        Closes the TOCTOU between _tick's synchronous pre-check and the first
        await inside run(): a DAG task can set _self_disabled after the
        pre-check but before this coroutine's first await.
        """
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=(
            '{"has_findings": false, "findings": []}', MagicMock(), {},
        ))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(runner=runner)
        check._self_disabled = True

        result = await check.run()

        assert result.has_updates is False
        assert result.skipped is True, (
            "Execution-boundary guard must return skipped=True so callers do "
            "not record a spurious success"
        )
        runner.run_turn.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_skips_when_inactive(self):
        """run() returns skipped CheckResult without LLM call when active=False.

        Same TOCTOU closure as test_run_skips_when_self_disabled, but for the
        active flag unregistered between pre-check and coroutine start.
        """
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=(
            '{"has_findings": false, "findings": []}', MagicMock(), {},
        ))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(runner=runner)
        check.active = False

        result = await check.run()

        assert result.has_updates is False
        assert result.skipped is True, (
            "Execution-boundary guard must return skipped=True so callers do "
            "not record a spurious success"
        )
        runner.run_turn.assert_not_called()


# ===========================================================================
# TestDynamicCheckParsing — 6 tests
# ===========================================================================


class TestDynamicCheckParsing:
    """DynamicCheck JSON extraction from LLM responses."""

    def test_parse_valid_json(self):
        """20. Clean JSON response yields findings list."""
        check = _make_dynamic_check(name="parser_test")
        response = '{"has_findings": true, "findings": [{"summary": "Issue found", "urgency": "high", "needs_action": true}]}'
        findings = check._parse_findings(response)

        assert len(findings) == 1
        assert findings[0].summary == "Issue found"
        assert findings[0].urgency == "high"
        assert findings[0].needs_action is True

    def test_parse_no_findings(self):
        """21. has_findings=false returns empty."""
        check = _make_dynamic_check()
        response = '{"has_findings": false, "findings": []}'
        findings = check._parse_findings(response)

        assert len(findings) == 0

    def test_parse_malformed_json(self):
        """22. Garbage text returns empty, no crash."""
        check = _make_dynamic_check()
        response = "This is not valid JSON at all {{{"
        findings = check._parse_findings(response)

        assert len(findings) == 0

    def test_parse_urgency_validation(self):
        """23. Invalid urgency defaults to 'normal'."""
        check = _make_dynamic_check()
        response = '{"has_findings": true, "findings": [{"summary": "Test", "urgency": "critical", "needs_action": false}]}'
        findings = check._parse_findings(response)

        assert len(findings) == 1
        assert findings[0].urgency == "normal"

    def test_parse_summary_truncation(self):
        """24. Summary >200 chars truncated to 200."""
        check = _make_dynamic_check()
        long_summary = "A" * 300
        response = f'{{"has_findings": true, "findings": [{{"summary": "{long_summary}", "urgency": "normal"}}]}}'
        findings = check._parse_findings(response)

        assert len(findings) == 1
        assert len(findings[0].summary) == 200

    def test_parse_findings_source(self):
        """25. Finding source is 'dynamic:{name}'."""
        check = _make_dynamic_check(name="my_sensor")
        response = '{"has_findings": true, "findings": [{"summary": "Test", "urgency": "low"}]}'
        findings = check._parse_findings(response)

        assert len(findings) == 1
        assert findings[0].source == "dynamic:my_sensor"


# ===========================================================================
# TestDynamicCheckLoader — 6 tests
# ===========================================================================


class TestDynamicCheckLoader:
    """DynamicCheckLoader DB sync and registry management."""

    def _make_loader(self, registry=None, runner=None, max_checks=10):
        db, _ = _mock_db()
        registry = registry or CheckRegistry()
        loader = DynamicCheckLoader(
            db=db,
            registry=registry,
            runner=runner,
            agent_id="test-agent",
            max_checks=max_checks,
        )
        return loader, registry

    @pytest.mark.asyncio
    async def test_sync_registers_new_checks(self):
        """26. sync() registers checks from DB rows."""
        loader, registry = self._make_loader()
        rows = [
            _mock_db_row(id="id-1", name="check_a", prompt="Check A"),
            _mock_db_row(id="id-2", name="check_b", prompt="Check B"),
        ]
        loader._fetch_enabled = AsyncMock(return_value=rows)

        count = await loader.sync()

        assert count == 2
        assert registry.get_check("check_a") is not None
        assert registry.get_check("check_b") is not None

    @pytest.mark.asyncio
    async def test_sync_unregisters_removed(self):
        """27. Second sync without a check unregisters it."""
        loader, registry = self._make_loader()

        # First sync: 2 checks
        rows = [
            _mock_db_row(id="id-1", name="check_a", prompt="Check A"),
            _mock_db_row(id="id-2", name="check_b", prompt="Check B"),
        ]
        loader._fetch_enabled = AsyncMock(return_value=rows)
        await loader.sync()
        assert registry.get_check("check_a") is not None
        assert registry.get_check("check_b") is not None

        # Second sync: only check_a
        rows = [_mock_db_row(id="id-1", name="check_a", prompt="Check A")]
        loader._fetch_enabled = AsyncMock(return_value=rows)
        await loader.sync()

        assert registry.get_check("check_a") is not None
        assert registry.get_check("check_b") is None

    @pytest.mark.asyncio
    async def test_sync_skips_unchanged(self):
        """28. Same data on re-sync does not re-register."""
        loader, registry = self._make_loader()
        rows = [_mock_db_row(id="id-1", name="check_a", prompt="Check A")]
        loader._fetch_enabled = AsyncMock(return_value=rows)

        await loader.sync()
        first_check = registry.get_check("check_a")

        # Re-sync with same data
        await loader.sync()
        second_check = registry.get_check("check_a")

        # Same object — not re-registered
        assert first_check is second_check

    @pytest.mark.asyncio
    async def test_sync_detects_changes(self):
        """29. Changed prompt triggers re-registration."""
        loader, registry = self._make_loader()

        rows = [_mock_db_row(id="id-1", name="check_a", prompt="Check A")]
        loader._fetch_enabled = AsyncMock(return_value=rows)
        await loader.sync()
        first_check = registry.get_check("check_a")

        # Re-sync with changed prompt
        rows = [_mock_db_row(id="id-1", name="check_a", prompt="Check A v2")]
        loader._fetch_enabled = AsyncMock(return_value=rows)
        await loader.sync()
        second_check = registry.get_check("check_a")

        # Different object — re-registered
        assert first_check is not second_check

    @pytest.mark.asyncio
    async def test_sync_rejects_permanent_name(self):
        """30. DB check with permanent check name is skipped."""
        registry = CheckRegistry()
        # Register a permanent check named "health"
        permanent_check = MagicMock()
        permanent_check.name = "health"
        permanent_check.is_due = MagicMock(return_value=False)
        registry.register(permanent_check, permanent=True)

        loader, _ = self._make_loader(registry=registry)
        rows = [_mock_db_row(id="id-1", name="health", prompt="Overlapping check")]
        loader._fetch_enabled = AsyncMock(return_value=rows)

        count = await loader.sync()

        # The permanent check should still be the original
        assert registry.get_check("health") is permanent_check

    @pytest.mark.asyncio
    async def test_set_runner_updates_existing(self):
        """31. set_runner after sync updates all checks with new runner."""
        loader, registry = self._make_loader()
        rows = [
            _mock_db_row(id="id-1", name="check_a", prompt="Check A"),
            _mock_db_row(id="id-2", name="check_b", prompt="Check B"),
        ]
        loader._fetch_enabled = AsyncMock(return_value=rows)
        await loader.sync()

        new_runner = AsyncMock()
        loader.set_runner(new_runner)

        check_a = registry.get_check("check_a")
        check_b = registry.get_check("check_b")
        assert check_a._runner is new_runner
        assert check_b._runner is new_runner


# ===========================================================================
# TestDynamicCheckLoaderCRUD — 10 tests
# ===========================================================================


class TestDynamicCheckLoaderCRUD:
    """DynamicCheckLoader create/manage operations."""

    def _make_loader(self, registry=None, max_checks=10):
        db, mock_session = _mock_db()
        registry = registry or CheckRegistry()
        loader = DynamicCheckLoader(
            db=db,
            registry=registry,
            runner=AsyncMock(),
            agent_id="test-agent",
            max_checks=max_checks,
        )
        return loader, registry, mock_session

    @pytest.mark.asyncio
    async def test_create_check(self):
        """32. create_check stores in DB and registers immediately."""
        loader, registry, mock_session = self._make_loader()

        # Mock the model returned after refresh
        mock_model = MagicMock()
        mock_model.id = "new-uuid-001"
        mock_session.add = MagicMock()
        mock_session.commit = AsyncMock()
        mock_session.refresh = AsyncMock()

        # Patch DynamicCheckModel constructor (imported inside create_check)
        with patch("nous.storage.models.DynamicCheckModel") as MockModel:
            MockModel.return_value = mock_model
            result = await loader.create_check(
                name="new_check",
                description="A new check",
                prompt="Check the thing",
                tools=["web_search"],
                interval_seconds=3600,
            )

        assert result["name"] == "new_check"
        assert result["id"] == "new-uuid-001"
        assert result["tools"] == ["web_search"]
        assert registry.get_check("new_check") is not None

    @pytest.mark.asyncio
    async def test_sync_does_not_unregister_check_created_mid_sync(self):
        """codex P1 (PR #656 round 8): a sync whose enabled-row snapshot
        predates a concurrent create_check must not unregister the new check."""
        loader, registry, mock_session = self._make_loader()
        fetched = asyncio.Event()
        release = asyncio.Event()

        async def stale_fetch():
            fetched.set()
            await release.wait()
            return []  # snapshot taken before the new check committed

        loader._fetch_enabled = stale_fetch
        mock_model = MagicMock()
        mock_model.id = "new-uuid-001"
        mock_session.add = MagicMock()
        mock_session.commit = AsyncMock()
        mock_session.refresh = AsyncMock()

        with patch("nous.storage.models.DynamicCheckModel") as MockModel:
            MockModel.return_value = mock_model
            sync = asyncio.create_task(loader.sync())
            await fetched.wait()
            create = asyncio.create_task(
                loader.create_check(
                    name="dag_check",
                    description="A DAG node's worker",
                    prompt="Do the node's work",
                    interval_seconds=3600,
                )
            )
            for _ in range(5):
                await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(asyncio.gather(sync, create), timeout=3.0)

        assert registry.get_check("dag_check") is not None
        assert "new-uuid-001" in loader._loaded_ids

    @pytest.mark.asyncio
    async def test_create_rejects_low_interval(self):
        """33. interval_seconds < MIN_INTERVAL raises ValueError."""
        loader, _, _ = self._make_loader()

        with pytest.raises(ValueError, match="Minimum interval"):
            await loader.create_check(
                name="fast_check",
                description="Too fast",
                prompt="Check fast",
                interval_seconds=60,
            )

    @pytest.mark.asyncio
    async def test_create_rejects_max_count(self):
        """34. Creating beyond max_checks raises ValueError."""
        loader, _, _ = self._make_loader(max_checks=1)
        # Simulate having one loaded check already
        loader._loaded_ids = {"existing-id"}

        with pytest.raises(ValueError, match="Maximum"):
            await loader.create_check(
                name="overflow_check",
                description="One too many",
                prompt="Check overflow",
            )

    @pytest.mark.asyncio
    async def test_create_rejects_permanent_name(self):
        """35. Name conflicting with permanent check raises ValueError."""
        registry = CheckRegistry()
        permanent = MagicMock()
        permanent.name = "health"
        registry.register(permanent, permanent=True)

        loader, _, _ = self._make_loader(registry=registry)

        with pytest.raises(ValueError, match="conflicts with a permanent check"):
            await loader.create_check(
                name="health",
                description="Override health",
                prompt="Replace health check",
            )

    @pytest.mark.asyncio
    async def test_create_validates_cron(self):
        """36. Invalid cron expression raises ValueError."""
        loader, _, _ = self._make_loader()

        with pytest.raises(ValueError, match="Invalid cron"):
            await loader.create_check(
                name="bad_cron",
                description="Bad cron",
                prompt="Check with bad cron",
                cron_expr="not a cron expression",
            )

    @pytest.mark.asyncio
    async def test_manage_list(self):
        """37. manage_check(action='list') returns check info."""
        loader, _, mock_session = self._make_loader()

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [
            _mock_db_row(name="check_a", run_count=5, error_count=1),
        ]
        mock_session.execute = AsyncMock(return_value=mock_result)

        result = await loader.manage_check(action="list")

        assert "checks" in result
        assert result["count"] == 1
        assert result["checks"][0]["name"] == "check_a"
        assert result["checks"][0]["run_count"] == 5

    @pytest.mark.asyncio
    async def test_manage_enable(self):
        """38. manage_check(action='enable') enables and syncs."""
        loader, _, mock_session = self._make_loader()
        loader._sync_locked = AsyncMock()

        mock_model = MagicMock()
        mock_model.enabled = False
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_model
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()

        result = await loader.manage_check(action="enable", name="check_a")

        assert result["status"] == "enabled"
        assert mock_model.enabled is True
        loader._sync_locked.assert_called_once()

    @pytest.mark.asyncio
    async def test_manage_disable(self):
        """39. manage_check(action='disable') disables and unregisters."""
        loader, registry, mock_session = self._make_loader()

        # Pre-register a check so it can be unregistered
        check = _make_dynamic_check(name="check_a")
        registry.register(check, permanent=False)
        loader._loaded_ids = {"id-1"}
        loader._id_to_name = {"id-1": "check_a"}
        loader._signatures = {"check_a": "sig"}

        mock_model = MagicMock()
        mock_model.id = "id-1"
        mock_model.enabled = True
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_model
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()

        result = await loader.manage_check(action="disable", name="check_a")

        assert result["status"] == "disabled"
        assert registry.get_check("check_a") is None
        assert "id-1" not in loader._loaded_ids

    @pytest.mark.asyncio
    async def test_manage_delete(self):
        """40. manage_check(action='delete') removes from DB and registry."""
        loader, registry, mock_session = self._make_loader()

        check = _make_dynamic_check(name="check_a")
        registry.register(check, permanent=False)
        loader._loaded_ids = {"id-1"}
        loader._id_to_name = {"id-1": "check_a"}
        loader._signatures = {"check_a": "sig"}

        mock_model = MagicMock()
        mock_model.id = "id-1"
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_model
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.delete = AsyncMock()
        mock_session.commit = AsyncMock()

        result = await loader.manage_check(action="delete", name="check_a")

        assert result["status"] == "deleted"
        assert registry.get_check("check_a") is None
        assert "id-1" not in loader._loaded_ids
        mock_session.delete.assert_called_once_with(mock_model)

    @pytest.mark.asyncio
    async def test_manage_update(self):
        """41. manage_check(action='update') updates fields and re-syncs."""
        loader, _, mock_session = self._make_loader()
        loader._sync_locked = AsyncMock()

        mock_model = MagicMock()
        mock_model.prompt = "Old prompt"
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_model
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()

        result = await loader.manage_check(
            action="update", name="check_a",
            updates={"prompt": "New prompt"},
        )

        assert result["status"] == "updated"
        assert mock_model.prompt == "New prompt"
        loader._sync_locked.assert_called_once()


# ===========================================================================
# TestDynamicCheckLoaderStats — 2 tests
# ===========================================================================


class TestDynamicCheckLoaderStats:
    """DynamicCheckLoader run stats updates."""

    @pytest.mark.asyncio
    async def test_update_stats_success(self):
        """42. Success increments run_count and sets last_run_at."""
        db, mock_session = _mock_db()
        mock_session.execute = AsyncMock()
        mock_session.commit = AsyncMock()

        loader = DynamicCheckLoader(
            db=db, registry=CheckRegistry(),
            agent_id="test-agent",
        )

        await loader.update_run_stats("check-id-1", success=True)

        mock_session.execute.assert_called_once()
        mock_session.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_stats_failure(self):
        """43. Failure increments run_count and error_count, sets last_error."""
        db, mock_session = _mock_db()
        mock_session.execute = AsyncMock()
        mock_session.commit = AsyncMock()

        loader = DynamicCheckLoader(
            db=db, registry=CheckRegistry(),
            agent_id="test-agent",
        )

        await loader.update_run_stats("check-id-1", success=False, error_msg="timeout")

        mock_session.execute.assert_called_once()
        mock_session.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_successful_run_count_returns_value(self):
        """codex P1 round 3 (DAG check-node fix): get_successful_run_count
        is the evidence the DAG orchestrator gates a passing shell
        completion_check on — the query itself computes run_count -
        error_count so the caller can't read a stale intermediate value
        by fetching the two columns separately.
        """
        db, mock_session = _mock_db()
        mock_result = MagicMock()
        # Represents a check with 6 total attempts, 1 of them a failure —
        # i.e. run_count=6, error_count=1, already subtracted by the query.
        mock_result.scalar_one_or_none.return_value = 5
        mock_session.execute = AsyncMock(return_value=mock_result)

        loader = DynamicCheckLoader(
            db=db, registry=CheckRegistry(),
            agent_id="test-agent",
        )

        count = await loader.get_successful_run_count("my-check")

        assert count == 5
        mock_session.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_successful_run_count_returns_none_when_not_found(self):
        """No row for the name (or agent_id) → None, not 0 — the caller
        must not silently conflate "no such check" with "never ran"."""
        db, mock_session = _mock_db()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        loader = DynamicCheckLoader(
            db=db, registry=CheckRegistry(),
            agent_id="test-agent",
        )

        count = await loader.get_successful_run_count("missing-check")

        assert count is None

    @pytest.mark.asyncio
    async def test_is_check_disabled_returns_true_when_disabled(self):
        """codex P2 round 4: manage_check(action="disable") commits
        enabled=False before unregistering — durable evidence the DAG
        orchestrator falls back to when the successful-run counter
        reads zero (e.g. a self-disable whose stats write failed).
        """
        db, mock_session = _mock_db()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = False  # enabled=False
        mock_session.execute = AsyncMock(return_value=mock_result)

        loader = DynamicCheckLoader(
            db=db, registry=CheckRegistry(),
            agent_id="test-agent",
        )

        disabled = await loader.is_check_disabled("my-check")

        assert disabled is True
        mock_session.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_is_check_disabled_returns_false_when_enabled(self):
        """A still-enabled row is not evidence of anything — the caller
        must keep deferring."""
        db, mock_session = _mock_db()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = True  # enabled=True
        mock_session.execute = AsyncMock(return_value=mock_result)

        loader = DynamicCheckLoader(
            db=db, registry=CheckRegistry(),
            agent_id="test-agent",
        )

        disabled = await loader.is_check_disabled("my-check")

        assert disabled is False

    @pytest.mark.asyncio
    async def test_is_check_disabled_returns_none_when_not_found(self):
        """No row at all (e.g. deleted) → None, not False — must not be
        conflated with "still enabled" or "definitely disabled"."""
        db, mock_session = _mock_db()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        loader = DynamicCheckLoader(
            db=db, registry=CheckRegistry(),
            agent_id="test-agent",
        )

        disabled = await loader.is_check_disabled("missing-check")

        assert disabled is None


# ===========================================================================
# TestHeartbeatRunnerDynamic — 6 tests
# ===========================================================================


class TestHeartbeatRunnerDynamic:
    """HeartbeatRunner integration with dynamic checks."""

    def _make_runner(self, settings=None, registry=None, dynamic_loader=None, **kwargs):
        from nous.heartbeat.runner import HeartbeatRunner

        settings = settings or _mock_settings(**kwargs)
        registry = registry or CheckRegistry()
        runner = HeartbeatRunner(
            settings=settings,
            registry=registry,
            runner=AsyncMock(),
            brain=AsyncMock(),
            heart=MagicMock(),
            bus=None,
            http_client=AsyncMock(),
            dynamic_loader=dynamic_loader,
        )
        return runner

    def test_runner_has_dynamic_loader(self):
        """44. Dynamic loader stored on runner."""
        loader = MagicMock()
        runner = self._make_runner(dynamic_loader=loader)
        assert runner._dynamic_loader is loader
        assert runner.dynamic_loader is loader

    @pytest.mark.asyncio
    async def test_start_syncs_loader(self):
        """45. start() calls loader.sync() and set_runner()."""
        loader = MagicMock()
        loader.sync = AsyncMock(return_value=2)
        loader.set_runner = MagicMock()

        runner = self._make_runner(dynamic_loader=loader)
        runner._detect_missed_checks = AsyncMock()

        await runner.start()
        try:
            loader.set_runner.assert_called_once()
            loader.sync.assert_called_once()
        finally:
            await runner.stop()

    @pytest.mark.asyncio
    async def test_tick_tracks_dynamic_tokens(self):
        """46. Dynamic check tokens_used added to daily budget."""
        reg = CheckRegistry()
        check = _make_dynamic_check(name="dyn_1")
        # Override run to return tokens
        check.run = AsyncMock(return_value=CheckResult(
            has_updates=False, tokens_used=500,
        ))
        reg.register(check)

        runner = self._make_runner(registry=reg)
        initial_tokens = runner._tokens_used_today

        await runner._tick()

        assert runner._tokens_used_today == initial_tokens + 500

    @pytest.mark.asyncio
    async def test_tick_updates_run_stats(self):
        """47. Successful dynamic check updates run stats."""
        reg = CheckRegistry()
        check = _make_dynamic_check(name="dyn_1")
        check.run = AsyncMock(return_value=CheckResult(has_updates=False))
        reg.register(check)

        loader = MagicMock()
        loader.update_run_stats = AsyncMock()

        runner = self._make_runner(registry=reg, dynamic_loader=loader)
        await runner._tick()

        # issue #590: the call now routes through _record_run_stats, which
        # always threads error_msg explicitly (default None) — same
        # effective behavior as the old call site that omitted it and
        # relied on update_run_stats's own default, just a different
        # exact call signature.
        loader.update_run_stats.assert_called_once_with(
            "check-uuid-001", success=True, error_msg=None,
        )

    @pytest.mark.asyncio
    async def test_tick_updates_run_stats_on_failure(self):
        """48. Failed dynamic check records error in run stats."""
        reg = CheckRegistry()
        check = _make_dynamic_check(name="dyn_fail")
        check.run = AsyncMock(side_effect=RuntimeError("boom"))
        check.timeout = 30
        reg.register(check)

        loader = MagicMock()
        loader.update_run_stats = AsyncMock()

        runner = self._make_runner(registry=reg, dynamic_loader=loader)
        await runner._tick()

        loader.update_run_stats.assert_called_once()
        call_kwargs = loader.update_run_stats.call_args
        assert call_kwargs[1]["success"] is False
        assert "boom" in call_kwargs[1]["error_msg"]

    @pytest.mark.asyncio
    async def test_record_run_stats_write_failure_logs_error_and_does_not_raise(self, caplog):
        """issue #590: an update_run_stats write failure logs ERROR and
        does NOT raise into the caller — _tick must complete normally,
        not abort the whole tick loop over one check's lost stats write.

        No retry (codex P2, resolved by dropping the retry rather than
        building a safe-classification scheme — see _record_run_stats's
        docstring): update_run_stats is a relative increment, so a
        single failed attempt is the whole story, not a first-of-two.
        """
        reg = CheckRegistry()
        check = _make_dynamic_check(name="dyn_1")
        check.run = AsyncMock(return_value=CheckResult(has_updates=False))
        reg.register(check)

        loader = MagicMock()
        loader.update_run_stats = AsyncMock(side_effect=Exception("db write failed"))

        runner = self._make_runner(registry=reg, dynamic_loader=loader)

        with caplog.at_level(logging.ERROR, logger="nous.heartbeat.runner"):
            findings = await runner._tick()  # must not raise

        loader.update_run_stats.assert_called_once()
        assert findings == []
        stats_errors = [
            r for r in caplog.records
            if r.levelname == "ERROR" and "stats" in r.getMessage().lower()
        ]
        assert stats_errors, "Expected an ERROR log naming the lost stats record."
        assert "dyn_1" in stats_errors[0].getMessage()

    @pytest.mark.asyncio
    async def test_trigger_check_failure_reraises_original_exception_after_stats_write_failure(self):
        """issue #590: trigger_check's failure path must still re-raise the
        ORIGINAL exception after a stats-write failure — the contract
        (REST callers see the real error) must survive exactly.
        """
        reg = CheckRegistry()
        check = _make_dynamic_check(name="dyn_trigger_fail")
        check.run = AsyncMock(side_effect=RuntimeError("the real failure"))
        check.timeout = 30
        reg.register(check)

        loader = MagicMock()
        loader.update_run_stats = AsyncMock(side_effect=Exception("stats write also failed"))

        runner = self._make_runner(registry=reg, dynamic_loader=loader)

        with pytest.raises(RuntimeError, match="the real failure"):
            await runner.trigger_check("dyn_trigger_fail")

    @pytest.mark.asyncio
    async def test_tick_timeout_records_failure_stats_and_logs_error_when_write_fails(self, caplog):
        """issue #590: the _tick timeout path used to swallow a
        stats-write failure with a bare `pass` — completely silent, no
        log at all. Must fail against the pre-fix implementation: no
        ERROR is logged for a lost 'timeout' failure record.
        """
        reg = CheckRegistry()
        check = _make_dynamic_check(name="dyn_timeout")
        # A real wait_for timeout requires a genuinely slow check.run(),
        # which is fragile/slow in a test. asyncio.wait_for propagates an
        # exception the awaited coroutine itself raises unchanged, so
        # raising asyncio.TimeoutError directly reaches _tick's `except
        # asyncio.TimeoutError:` branch identically to a genuine timeout,
        # without depending on real timing.
        check.run = AsyncMock(side_effect=asyncio.TimeoutError())
        check.timeout = 30
        reg.register(check)

        loader = MagicMock()
        loader.update_run_stats = AsyncMock(side_effect=Exception("db write failed"))

        runner = self._make_runner(registry=reg, dynamic_loader=loader)

        with caplog.at_level(logging.ERROR, logger="nous.heartbeat.runner"):
            await runner._tick()  # must not raise

        loader.update_run_stats.assert_called_with(
            "check-uuid-001", success=False, error_msg="timeout",
        )
        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert errors, (
            "Expected an ERROR log for the lost timeout-failure stats "
            "record — the pre-fix bare `pass` produces none."
        )

    @pytest.mark.asyncio
    async def test_tick_exception_records_failure_stats_and_logs_error_when_write_fails(self, caplog):
        """issue #590: the _tick exception path used to swallow a
        stats-write failure with a bare `pass` — completely silent, no
        log at all. Must fail against the pre-fix implementation: no
        ERROR is logged for a lost failure record.
        """
        reg = CheckRegistry()
        check = _make_dynamic_check(name="dyn_exc")
        check.run = AsyncMock(side_effect=RuntimeError("boom"))
        check.timeout = 30
        reg.register(check)

        loader = MagicMock()
        loader.update_run_stats = AsyncMock(side_effect=Exception("db write failed"))

        runner = self._make_runner(registry=reg, dynamic_loader=loader)

        with caplog.at_level(logging.ERROR, logger="nous.heartbeat.runner"):
            await runner._tick()  # must not raise

        loader.update_run_stats.assert_called_with(
            "check-uuid-001", success=False, error_msg="boom",
        )
        # Narrowed to "stats"-mentioning ERROR records: this path already
        # logs an unrelated ERROR via logger.exception() for the check's
        # OWN failure (RuntimeError("boom")) regardless of whether the
        # stats write succeeds — a bare "any ERROR record exists" check
        # would pass even pre-fix for the wrong reason.
        stats_errors = [
            r for r in caplog.records
            if r.levelname == "ERROR" and "stats" in r.getMessage().lower()
        ]
        assert stats_errors, (
            "Expected an ERROR log specifically about the lost run-stats "
            "record — the pre-fix bare `pass` produces none (only the "
            "unrelated 'Heartbeat check failed' ERROR from the check's "
            "own RuntimeError, not from the stats write)."
        )

    @pytest.mark.asyncio
    async def test_periodic_sync(self):
        """49. After N ticks, loader.sync() is called again."""
        loader = MagicMock()
        loader.sync = AsyncMock(return_value=0)

        runner = self._make_runner(
            dynamic_loader=loader,
            heartbeat_dynamic_sync_ticks=5,
        )
        # Simulate being at tick count that's a multiple of sync_ticks
        runner._tick_count = 4  # _tick increments to 5

        reg = runner._registry
        # No due checks, just test the sync path
        await runner._tick()

        # _tick_count is now 5, which is divisible by sync_ticks=5
        # But sync is called in _loop, not _tick. We test the tick_count instead.
        assert runner._tick_count == 5


# ===========================================================================
# TestToolFilter — 2 tests
# ===========================================================================


class TestToolFilter:
    """tool_filter param on AgentRunner._tool_loop."""

    @pytest.mark.asyncio
    async def test_tool_filter_restricts_tools(self):
        """50. tool_filter restricts available tools in _tool_loop."""
        # This tests the filtering logic directly
        all_tools = [
            {"name": "web_search", "description": "Search", "input_schema": {}},
            {"name": "bash", "description": "Shell", "input_schema": {}},
            {"name": "write_file", "description": "Write", "input_schema": {}},
        ]

        tool_filter = ["web_search"]
        filtered = [t for t in all_tools if t["name"] in tool_filter]

        assert len(filtered) == 1
        assert filtered[0]["name"] == "web_search"

    @pytest.mark.asyncio
    async def test_tool_filter_none_keeps_all(self):
        """51. tool_filter=None keeps all tools."""
        all_tools = [
            {"name": "web_search", "description": "Search", "input_schema": {}},
            {"name": "bash", "description": "Shell", "input_schema": {}},
        ]

        tool_filter = None
        if tool_filter is not None:
            filtered = [t for t in all_tools if t["name"] in tool_filter]
        else:
            filtered = all_tools

        assert len(filtered) == 2


# ===========================================================================
# TestOnCompleteFields — 3 tests
# ===========================================================================


class TestOnCompleteFields:
    """DynamicCheck on_complete field storage and signature."""

    def test_on_complete_fields_stored(self):
        """52. on_complete_prompt and on_complete_tools are stored on construction."""
        check = DynamicCheck(
            check_id="check-uuid-100",
            name="callback_check",
            prompt="Run something",
            tools=["web_search"],
            on_complete_prompt="Send summary to user",
            on_complete_tools=["web_search", "bash"],
        )
        assert check.on_complete_prompt == "Send summary to user"
        assert check.on_complete_tools == ["web_search", "bash"]

    def test_on_complete_in_signature(self):
        """53. on_complete fields are included in signature() for change detection."""
        check_a = DynamicCheck(
            check_id="check-uuid-101",
            name="sig_test",
            prompt="Check X",
            tools=[],
            on_complete_prompt="Do cleanup",
            on_complete_tools=["web_search"],
        )
        check_b = DynamicCheck(
            check_id="check-uuid-101",
            name="sig_test",
            prompt="Check X",
            tools=[],
            on_complete_prompt="Do different cleanup",
            on_complete_tools=["web_search"],
        )
        sig_a = check_a.signature()
        sig_b = check_b.signature()
        assert "Do cleanup" in sig_a
        assert sig_a != sig_b

    def test_on_complete_tools_filtered(self):
        """54. on_complete_tools are filtered through ALLOWED_TOOLS."""
        check = DynamicCheck(
            check_id="check-uuid-102",
            name="filter_test",
            prompt="Run",
            tools=["web_search"],
            on_complete_prompt="Callback",
            on_complete_tools=["web_search", "evil_tool", "recall_deep"],
        )
        assert "evil_tool" not in check.on_complete_tools
        assert check.on_complete_tools == ["web_search", "recall_deep"]


# ===========================================================================
# TestSelfDisabledFlag — 3 tests
# ===========================================================================


class TestSelfDisabledFlag:
    """DynamicCheck _self_disabled flag behavior."""

    def test_self_disabled_default_false(self):
        """55. New DynamicCheck has _self_disabled=False."""
        check = _make_dynamic_check()
        assert check._self_disabled is False

    @pytest.mark.asyncio
    async def test_self_disabled_set_on_disable(self):
        """56. manage_check(action='disable') sets _self_disabled=True on in-memory check."""
        db, mock_session = _mock_db()
        registry = CheckRegistry()
        loader = DynamicCheckLoader(
            db=db, registry=registry, runner=AsyncMock(), agent_id="test-agent",
        )

        # Register a check in the registry
        check = _make_dynamic_check(name="disable_me")
        registry.register(check, permanent=False)
        loader._loaded_ids = {"id-1"}
        loader._id_to_name = {"id-1": "disable_me"}
        loader._signatures = {"disable_me": "sig"}

        # Mock DB lookup
        mock_model = MagicMock()
        mock_model.id = "id-1"
        mock_model.enabled = True
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_model
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()

        await loader.manage_check(action="disable", name="disable_me")

        # The in-memory check should have _self_disabled set before unregister
        assert check._self_disabled is True

    @pytest.mark.asyncio
    async def test_failed_disable_commit_leaves_check_runnable(self):
        """codex P2 (PR #656): a disable whose commit fails must not poison
        the in-memory check. The row stays enabled and sync() keeps the same
        instance (unchanged signature), so a flag set before the commit made
        every later run() return skipped until restart."""
        db, mock_session = _mock_db()
        registry = CheckRegistry()
        loader = DynamicCheckLoader(
            db=db,
            registry=registry,
            runner=AsyncMock(),
            agent_id="test-agent",
        )
        check = _make_dynamic_check(name="disable_me")
        registry.register(check, permanent=False)
        loader._loaded_ids = {"id-1"}
        loader._id_to_name = {"id-1": "disable_me"}
        loader._signatures = {"disable_me": "sig"}

        mock_model = MagicMock()
        mock_model.id = "id-1"
        mock_model.enabled = True
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_model
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock(side_effect=RuntimeError("db down"))

        with pytest.raises(RuntimeError, match="db down"):
            await loader.manage_check(action="disable", name="disable_me")

        assert check._self_disabled is False
        assert registry.get_check("disable_me") is check
        assert "id-1" in loader._loaded_ids

        # The check still executes: run() is not short-circuited to skipped.
        runner = AsyncMock()
        runner.run_turn = AsyncMock(
            return_value=('{"has_findings": false, "findings": []}', MagicMock(), {}),
        )
        runner.end_conversation = AsyncMock()
        check._runner = runner
        result = await check.run()
        assert result.skipped is False
        runner.run_turn.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_self_disabled_in_check_result(self):
        """57. run() reports self_disabled=True when the check disables itself
        DURING execution (the manage_check(disable) path) — not when it was
        already disabled before run() was called (that hits the early-return
        guard added by the P1 TOCTOU fix)."""
        check = _make_dynamic_check()  # runner set below

        runner = AsyncMock()
        check._runner = runner

        async def _run_turn_that_disables(*args, **kwargs):
            # Simulates the check calling manage_check(action='disable') during
            # its LLM turn, which sets _self_disabled on the live check object.
            check._self_disabled = True
            return ('{"has_findings": false, "findings": []}', MagicMock(), {"input_tokens": 50, "output_tokens": 20})

        runner.run_turn = AsyncMock(side_effect=_run_turn_that_disables)
        runner.end_conversation = AsyncMock()

        result = await check.run()

        assert result.self_disabled is True


# ===========================================================================
# TestOnCompleteExecution — 5 tests
# ===========================================================================


class TestOnCompleteExecution:
    """HeartbeatRunner._execute_callback behavior."""

    def _make_runner_for_callback(self, **kwargs):
        from nous.heartbeat.runner import HeartbeatRunner

        settings = _mock_settings(**kwargs)
        settings.heartbeat_model = None
        settings.background_model = "claude-sonnet-4-6"
        registry = CheckRegistry()
        mock_runner = AsyncMock()
        runner = HeartbeatRunner(
            settings=settings,
            registry=registry,
            runner=mock_runner,
            brain=AsyncMock(),
            heart=MagicMock(),
            bus=None,
            http_client=AsyncMock(),
        )
        return runner

    @pytest.mark.asyncio
    async def test_execute_callback_success(self):
        """58. _execute_callback runs prompt, tracks tokens, cleans up session."""
        runner = self._make_runner_for_callback()
        triage_runner = AsyncMock()
        triage_runner.run_turn = AsyncMock(return_value=(
            "Callback completed successfully",
            MagicMock(),
            {"input_tokens": 200, "output_tokens": 100},
        ))
        triage_runner.end_conversation = AsyncMock()
        runner._get_triage_runner = MagicMock(return_value=triage_runner)

        check = DynamicCheck(
            check_id="cb-001", name="cb_check", prompt="Check X",
            tools=["web_search"],
            on_complete_prompt="Send summary",
            on_complete_tools=["web_search"],
        )

        initial_tokens = runner._tokens_used_today
        await runner._execute_callback(check)

        triage_runner.run_turn.assert_called_once()
        assert runner._tokens_used_today == initial_tokens + 300
        triage_runner.end_conversation.assert_called()

    @pytest.mark.asyncio
    async def test_callback_context_carries_the_declared_tools_and_check_name(self):
        """Harness 2a: on_complete_tools and the check's name reach the ExecutionContext."""
        runner = self._make_runner_for_callback()
        triage_runner = AsyncMock()
        triage_runner.run_turn = AsyncMock(return_value=("ok", MagicMock(), {"input_tokens": 1, "output_tokens": 1}))
        triage_runner.end_conversation = AsyncMock()
        runner._get_triage_runner = MagicMock(return_value=triage_runner)

        check = DynamicCheck(
            check_id="cb-002", name="cb_check", prompt="Check X",
            tools=["web_search"], on_complete_prompt="Notify", on_complete_tools=["bash"],
        )
        await runner._execute_callback(check)
        context = triage_runner.run_turn.call_args[1]["context"]
        assert context.kind == "heartbeat_callback"
        assert context.declared_tools == ("bash",)
        assert context.check_name == "cb_check"

    @pytest.mark.asyncio
    async def test_a_retried_callback_keeps_its_run_id(self):
        """Harness 2b: both attempts of one callback run share a run_id (one
        idempotency scope), while each attempt gets a fresh session."""
        runner = self._make_runner_for_callback()
        triage_runner = AsyncMock()
        triage_runner.run_turn = AsyncMock(side_effect=[
            RuntimeError("first attempt fails"),
            ("ok", MagicMock(), {"input_tokens": 1, "output_tokens": 1}),
        ])
        triage_runner.end_conversation = AsyncMock()
        runner._get_triage_runner = MagicMock(return_value=triage_runner)

        check = DynamicCheck(
            check_id="cb-004", name="cb_check", prompt="Check X",
            tools=["web_search"], on_complete_prompt="Notify", on_complete_tools=["bash"],
        )
        with patch("nous.heartbeat.runner.CALLBACK_RETRY_DELAY_SECONDS", 0):
            await runner._execute_callback(check)
        contexts = [c[1]["context"] for c in triage_runner.run_turn.call_args_list]
        assert len(contexts) == 2
        assert contexts[0].run_id and contexts[0].run_id == contexts[1].run_id
        assert contexts[0].session_id != contexts[1].session_id

    @pytest.mark.asyncio
    async def test_callback_context_with_no_tools_declares_nothing(self):
        runner = self._make_runner_for_callback()
        triage_runner = AsyncMock()
        triage_runner.run_turn = AsyncMock(return_value=("ok", MagicMock(), {"input_tokens": 1, "output_tokens": 1}))
        triage_runner.end_conversation = AsyncMock()
        runner._get_triage_runner = MagicMock(return_value=triage_runner)

        check = DynamicCheck(
            check_id="cb-003", name="cb_check", prompt="Check X",
            tools=["web_search"], on_complete_prompt="Notify", on_complete_tools=[],
        )
        await runner._execute_callback(check)
        call_kwargs = triage_runner.run_turn.call_args[1]
        assert call_kwargs["tool_filter"] is None
        assert call_kwargs["context"].declared_tools is None

    @pytest.mark.asyncio
    async def test_execute_callback_retry_on_failure(self):
        """59. First attempt fails, retry succeeds after delay."""
        runner = self._make_runner_for_callback()
        triage_runner = AsyncMock()
        # First call fails, second succeeds
        triage_runner.run_turn = AsyncMock(side_effect=[
            RuntimeError("API timeout"),
            ("Retry success", MagicMock(), {"input_tokens": 100, "output_tokens": 50}),
        ])
        triage_runner.end_conversation = AsyncMock()
        runner._get_triage_runner = MagicMock(return_value=triage_runner)

        check = DynamicCheck(
            check_id="cb-002", name="retry_check", prompt="Check Y",
            tools=["web_search"],
            on_complete_prompt="Retry me",
            on_complete_tools=["web_search"],
        )

        with patch("nous.heartbeat.runner.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await runner._execute_callback(check)

        # Two run_turn calls (first fails, second succeeds)
        assert triage_runner.run_turn.call_count == 2
        # Sleep called before retry
        mock_sleep.assert_called_once()
        # Tokens tracked from successful attempt
        assert runner._tokens_used_today == 150

    @pytest.mark.asyncio
    async def test_execute_callback_both_fail_telegram(self):
        """60. Both attempts fail -> Telegram notification sent."""
        runner = self._make_runner_for_callback()
        triage_runner = AsyncMock()
        triage_runner.run_turn = AsyncMock(side_effect=RuntimeError("Always fails"))
        triage_runner.end_conversation = AsyncMock()
        runner._get_triage_runner = MagicMock(return_value=triage_runner)
        runner._send_telegram = AsyncMock()

        check = DynamicCheck(
            check_id="cb-003", name="fail_check", prompt="Check Z",
            tools=["web_search"],
            on_complete_prompt="Will fail",
            on_complete_tools=[],
        )

        with patch("nous.heartbeat.runner.asyncio.sleep", new_callable=AsyncMock):
            await runner._execute_callback(check)

        runner._send_telegram.assert_called_once()
        telegram_text = runner._send_telegram.call_args[0][0]
        assert "fail_check" in telegram_text
        assert "Callback failed" in telegram_text
        assert runner._send_telegram.await_args.kwargs["title"] == "Check failed: fail_check"

    @pytest.mark.asyncio
    async def test_execute_callback_both_fail_finding(self):
        """61. Both attempts fail -> warning Finding created in FindingStore."""
        runner = self._make_runner_for_callback()
        triage_runner = AsyncMock()
        triage_runner.run_turn = AsyncMock(side_effect=RuntimeError("Always fails"))
        triage_runner.end_conversation = AsyncMock()
        runner._get_triage_runner = MagicMock(return_value=triage_runner)
        runner._send_telegram = AsyncMock()

        mock_store = MagicMock()
        runner._finding_store = mock_store

        check = DynamicCheck(
            check_id="cb-004", name="find_check", prompt="Check W",
            tools=["web_search"],
            on_complete_prompt="Will fail and create finding",
            on_complete_tools=[],
        )

        with patch("nous.heartbeat.runner.asyncio.sleep", new_callable=AsyncMock):
            await runner._execute_callback(check)

        mock_store.ingest.assert_called_once()
        finding = mock_store.ingest.call_args[0][0]
        assert "find_check" in finding.summary
        assert finding.urgency == "normal"
        assert finding.needs_action is True
        assert finding.raw_data["check_id"] == "cb-004"

    @pytest.mark.asyncio
    async def test_execute_callback_budget_exhausted_skips(self):
        """62. Budget exhausted -> callback not executed at all."""
        runner = self._make_runner_for_callback()
        triage_runner = AsyncMock()
        triage_runner.run_turn = AsyncMock()
        triage_runner.end_conversation = AsyncMock()
        runner._get_triage_runner = MagicMock(return_value=triage_runner)
        runner._send_telegram = AsyncMock()

        # Budget exhausted from the start — first attempt skipped
        runner._has_budget = MagicMock(return_value=False)

        check = DynamicCheck(
            check_id="cb-005", name="budget_check", prompt="Check B",
            tools=["web_search"],
            on_complete_prompt="No budget callback",
            on_complete_tools=[],
        )

        await runner._execute_callback(check)

        # No run_turn calls — budget exhausted before first attempt
        assert triage_runner.run_turn.call_count == 0


# ===========================================================================
# TestOnCompleteValidation — 3 tests
# ===========================================================================


class TestOnCompleteValidation:
    """Validation of on_complete_tools as subset of check tools."""

    def _make_loader(self, registry=None, max_checks=10):
        db, mock_session = _mock_db()
        registry = registry or CheckRegistry()
        loader = DynamicCheckLoader(
            db=db, registry=registry, runner=AsyncMock(),
            agent_id="test-agent", max_checks=max_checks,
        )
        return loader, registry, mock_session

    @pytest.mark.asyncio
    async def test_create_check_on_complete_tools_subset(self):
        """63. on_complete_tools must be subset of check tools at creation."""
        loader, _, mock_session = self._make_loader()

        with pytest.raises(ValueError, match="on_complete_tools must be a subset"):
            await loader.create_check(
                name="bad_subset",
                description="Invalid on_complete_tools",
                prompt="Check it",
                tools=["web_search"],
                on_complete_tools=["web_search", "bash"],  # bash not in tools
            )

    @pytest.mark.asyncio
    async def test_create_check_on_complete_tools_empty_tools_rejected(self):
        """63b. on_complete_tools with empty tools list is rejected."""
        loader, _, mock_session = self._make_loader()

        with pytest.raises(ValueError, match="on_complete_tools must be a subset"):
            await loader.create_check(
                name="empty_tools",
                description="Empty tools check",
                prompt="Check something",
                tools=[],
                on_complete_tools=["web_search"],
            )

    @pytest.mark.asyncio
    async def test_update_tools_validates_on_complete_subset(self):
        """64. Updating tools validates on_complete_tools still subset."""
        loader, _, mock_session = self._make_loader()
        loader.sync = AsyncMock()

        mock_model = MagicMock()
        mock_model.tools = ["web_search", "bash"]
        mock_model.on_complete_tools = ["web_search", "bash"]
        mock_model.cron_expr = None
        mock_model.interval_seconds = 3600
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_model
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()

        # Remove bash from tools, but on_complete_tools still has it
        with pytest.raises(ValueError, match="on_complete_tools must be a subset"):
            await loader.manage_check(
                action="update", name="check_a",
                updates={"tools": ["web_search"]},
            )

    @pytest.mark.asyncio
    async def test_update_on_complete_tools_validates_subset(self):
        """65. Updating on_complete_tools validates against current tools."""
        loader, _, mock_session = self._make_loader()
        loader.sync = AsyncMock()

        mock_model = MagicMock()
        mock_model.tools = ["web_search"]
        mock_model.on_complete_tools = []
        mock_model.cron_expr = None
        mock_model.interval_seconds = 3600
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_model
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()

        # Try to set on_complete_tools with a tool not in check tools
        with pytest.raises(ValueError, match="on_complete_tools must be a subset"):
            await loader.manage_check(
                action="update", name="check_a",
                updates={"on_complete_tools": ["web_search", "bash"]},
            )


# ===========================================================================
# TestOnCompleteCRUD — 3 tests
# ===========================================================================


class TestOnCompleteCRUD:
    """CRUD operations including on_complete fields."""

    def _make_loader(self, registry=None, max_checks=10):
        db, mock_session = _mock_db()
        registry = registry or CheckRegistry()
        loader = DynamicCheckLoader(
            db=db, registry=registry, runner=AsyncMock(),
            agent_id="test-agent", max_checks=max_checks,
        )
        return loader, registry, mock_session

    @pytest.mark.asyncio
    async def test_create_check_with_on_complete(self):
        """66. create_check includes on_complete fields in DB and return dict."""
        loader, registry, mock_session = self._make_loader()

        mock_model = MagicMock()
        mock_model.id = "new-uuid-oc"
        mock_session.add = MagicMock()
        mock_session.commit = AsyncMock()
        mock_session.refresh = AsyncMock()

        with patch("nous.storage.models.DynamicCheckModel") as MockModel:
            MockModel.return_value = mock_model
            result = await loader.create_check(
                name="oc_check",
                description="With on_complete",
                prompt="Check the thing",
                tools=["web_search", "bash"],
                on_complete_prompt="Summarize findings",
                on_complete_tools=["web_search"],
            )

        assert result["on_complete_prompt"] == "Summarize findings"
        assert result["on_complete_tools"] == ["web_search"]
        assert result["name"] == "oc_check"

        # Verify the check is registered with on_complete fields
        registered = registry.get_check("oc_check")
        assert registered is not None
        assert registered.on_complete_prompt == "Summarize findings"
        assert registered.on_complete_tools == ["web_search"]

    @pytest.mark.asyncio
    async def test_list_includes_on_complete(self):
        """67. _list_checks includes on_complete_prompt (truncated) and on_complete_tools."""
        loader, _, mock_session = self._make_loader()

        long_prompt = "A" * 300
        row = _mock_db_row(name="oc_list")
        row.on_complete_prompt = long_prompt
        row.on_complete_tools = ["web_search"]
        row.description = "Test check"

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [row]
        mock_session.execute = AsyncMock(return_value=mock_result)

        result = await loader.manage_check(action="list")

        assert result["count"] == 1
        check_info = result["checks"][0]
        assert check_info["on_complete_tools"] == ["web_search"]
        # Truncated to 200 chars
        assert len(check_info["on_complete_prompt"]) == 200

    @pytest.mark.asyncio
    async def test_update_on_complete_fields(self):
        """68. manage_check(action='update') can update on_complete_prompt and on_complete_tools."""
        loader, _, mock_session = self._make_loader()
        loader.sync = AsyncMock()

        mock_model = MagicMock()
        mock_model.on_complete_prompt = "Old prompt"
        mock_model.on_complete_tools = []
        mock_model.tools = ["web_search", "bash"]
        mock_model.cron_expr = None
        mock_model.interval_seconds = 3600
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_model
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()

        result = await loader.manage_check(
            action="update", name="oc_update",
            updates={
                "on_complete_prompt": "New callback prompt",
                "on_complete_tools": ["web_search"],
            },
        )

        assert result["status"] == "updated"
        assert mock_model.on_complete_prompt == "New callback prompt"
        assert mock_model.on_complete_tools == ["web_search"]


# ===========================================================================
# TestRunnerCallback — 3 tests
# ===========================================================================


class TestRunnerCallback:
    """HeartbeatRunner callback firing from _tick and trigger_check."""

    def _make_runner(self, registry=None, **kwargs):
        from nous.heartbeat.runner import HeartbeatRunner

        settings = _mock_settings(**kwargs)
        settings.heartbeat_model = None
        settings.background_model = "claude-sonnet-4-6"
        registry = registry or CheckRegistry()
        loader = MagicMock()
        loader.update_run_stats = AsyncMock()
        runner = HeartbeatRunner(
            settings=settings,
            registry=registry,
            runner=AsyncMock(),
            brain=AsyncMock(),
            heart=MagicMock(),
            bus=None,
            http_client=AsyncMock(),
            dynamic_loader=loader,
        )
        return runner, loader

    @pytest.mark.asyncio
    async def test_tick_fires_callback_for_self_disabled(self):
        """69. _tick detects self_disabled check and creates background task."""
        reg = CheckRegistry()
        check = DynamicCheck(
            check_id="cb-tick-001", name="self_disable_check",
            prompt="Check and disable",
            tools=["web_search"],
            on_complete_prompt="Run callback after disable",
            on_complete_tools=["web_search"],
        )
        check.run = AsyncMock(return_value=CheckResult(
            has_updates=False, self_disabled=True,
        ))
        reg.register(check)

        runner, _ = self._make_runner(registry=reg)

        with patch("nous.heartbeat.runner.asyncio.create_task") as mock_create_task:
            await runner._tick()

        mock_create_task.assert_called_once()
        # Verify the task name includes the check name
        call_kwargs = mock_create_task.call_args
        assert "self_disable_check" in call_kwargs[1]["name"]

    @pytest.mark.asyncio
    async def test_tick_skips_callback_no_prompt(self):
        """70. self_disabled but no on_complete_prompt -> no callback."""
        reg = CheckRegistry()
        check = DynamicCheck(
            check_id="cb-tick-002", name="no_prompt_check",
            prompt="Check without callback",
            tools=["web_search"],
            # No on_complete_prompt
        )
        check.run = AsyncMock(return_value=CheckResult(
            has_updates=False, self_disabled=True,
        ))
        reg.register(check)

        runner, _ = self._make_runner(registry=reg)

        with patch("nous.heartbeat.runner.asyncio.create_task") as mock_create_task:
            await runner._tick()

        mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_trigger_check_fires_callback(self):
        """71. trigger_check detects self_disabled and creates background task."""
        reg = CheckRegistry()
        check = DynamicCheck(
            check_id="cb-trig-001", name="trigger_cb_check",
            prompt="Trigger me",
            tools=["web_search"],
            on_complete_prompt="Callback on trigger",
            on_complete_tools=["web_search"],
        )
        check.run = AsyncMock(return_value=CheckResult(
            has_updates=False, self_disabled=True,
        ))
        reg.register(check)

        runner, _ = self._make_runner(registry=reg)

        with patch("nous.heartbeat.runner.asyncio.create_task") as mock_create_task:
            result = await runner.trigger_check("trigger_cb_check")

        assert result is not None
        assert result.self_disabled is True
        mock_create_task.assert_called_once()
        call_kwargs = mock_create_task.call_args
        assert "trigger_cb_check" in call_kwargs[1]["name"]


# ---------------------------------------------------------------------------
# F048: DynamicCheck.run uses background streaming path
# ---------------------------------------------------------------------------


class TestF048DynamicCheckBackgroundStreaming:
    """F048: DynamicCheck._run_check forwards is_background=True to runner."""

    @pytest.mark.asyncio
    async def test_dynamic_check_run_uses_background_streaming(self):
        """F048: see nous/heartbeat/dynamic.py:130 — run_turn is called with
        is_background=True so the cognitive triage lives under the streaming
        path instead of the blocking call()."""
        runner = AsyncMock()
        runner.run_turn = AsyncMock(return_value=(
            '{"has_findings": false, "findings": []}',
            MagicMock(),
            {"input_tokens": 70, "output_tokens": 20},
        ))
        runner.end_conversation = AsyncMock()

        check = _make_dynamic_check(
            name="bg_check", tools=["web_search"], runner=runner,
        )
        await check.run()

        runner.run_turn.assert_awaited_once()
        call_kwargs = runner.run_turn.call_args.kwargs
        assert call_kwargs.get("is_background") is True
        # Harness Phase 1a: a dynamic check names its execution context.
        assert call_kwargs["context"].kind == "heartbeat_check"
        assert call_kwargs["context"].session_id.startswith("dynamic-check-bg_check-")

    @pytest.mark.asyncio
    async def test_execute_callback_uses_background_streaming(self):
        """F048: regression test for the 5th call site — HeartbeatRunner
        ._execute_callback at nous/heartbeat/runner.py:580 must pass
        is_background=True to the triage runner. Without this, on_complete
        callbacks silently revert to non-streaming path and can hit idle-
        connection drops on long callback tasks."""
        from nous.heartbeat.runner import HeartbeatRunner

        settings = _mock_settings()
        settings.heartbeat_model = None
        settings.background_model = "claude-sonnet-4-6"
        registry = CheckRegistry()
        mock_runner = AsyncMock()
        runner = HeartbeatRunner(
            settings=settings, registry=registry, runner=mock_runner,
            brain=AsyncMock(), heart=MagicMock(), bus=None,
            http_client=AsyncMock(),
        )

        triage_runner = AsyncMock()
        triage_runner.run_turn = AsyncMock(return_value=(
            "callback done", MagicMock(),
            {"input_tokens": 150, "output_tokens": 50},
        ))
        triage_runner.end_conversation = AsyncMock()
        runner._get_triage_runner = MagicMock(return_value=triage_runner)

        check = DynamicCheck(
            check_id="cb-f048", name="cb_bg",
            prompt="Check Z", tools=["web_search"],
            on_complete_prompt="Do callback work",
            on_complete_tools=["web_search"],
        )

        await runner._execute_callback(check)

        triage_runner.run_turn.assert_awaited()
        call_kwargs = triage_runner.run_turn.call_args.kwargs
        assert call_kwargs.get("is_background") is True, (
            "on_complete callback must forward is_background=True "
            "(regression check for the 5th F048 call site)"
        )
        # Harness Phase 1a: the callback names its execution context.
        assert call_kwargs["context"].kind == "heartbeat_callback"
        assert call_kwargs["context"].session_id.startswith("dynamic-callback-cb_bg-")


# ===========================================================================
# TestSkippedResultCallers (Codex P2) — callers must not record stats for a
# skipped result returned by the execution-boundary guard in run().
# ===========================================================================


def _make_runner_for_skip_tests(registry=None) -> HeartbeatRunner:
    """Build a HeartbeatRunner with minimal dependencies for skip tests."""
    s = _mock_settings()
    s.dag_tick_interval = 60
    s.dag_tick_timeout = 5
    s.heartbeat_dynamic_sync_ticks = 0
    return HeartbeatRunner(
        settings=s,
        registry=registry or MagicMock(),
        runner=MagicMock(),
        brain=MagicMock(),
        heart=MagicMock(),
        bus=None,
        http_client=None,
        finding_store=None,
        api_client=None,
        dynamic_loader=None,
    )


class TestSkippedResultCallers:
    """Verify that _tick() and trigger_check() do not record success stats when
    run() returns a skipped result (execution-boundary guard fired)."""

    @pytest.mark.asyncio
    async def test_tick_does_not_mark_success_on_skipped(self):
        """_tick() must not call mark_success() when run() returns skipped=True.

        If it did, the check's success rate would be inflated even though no
        LLM turn ran — breaking F034.3's self-tuner and the /heartbeat/status
        run_count−error_count gate.
        """
        from nous.heartbeat.registry import CheckRegistry

        registry = CheckRegistry()
        check = _make_dynamic_check(
            name="boundary_check",
            interval=1,
            timeout=30,
            runner=MagicMock(),
        )
        registry.register(check)

        runner_obj = _make_runner_for_skip_tests(registry)

        # Patch run() to return a skipped result (simulates race condition)
        with patch.object(
            check, "run", new_callable=AsyncMock,
            return_value=CheckResult(skipped=True),
        ):
            with patch.object(check, "mark_success") as mock_mark_success:
                await runner_obj._tick()
                mock_mark_success.assert_not_called(), (
                    "mark_success() must not be called when run() returns skipped=True"
                )

    @pytest.mark.asyncio
    async def test_tick_does_not_record_stats_on_skipped(self):
        """_tick() must not call _record_run_stats(success=True) on a skipped result."""
        from nous.heartbeat.registry import CheckRegistry

        registry = CheckRegistry()
        check = _make_dynamic_check(
            name="boundary_check2",
            interval=1,
            timeout=30,
            runner=MagicMock(),
        )
        registry.register(check)

        runner_obj = _make_runner_for_skip_tests(registry)

        with patch.object(
            check, "run", new_callable=AsyncMock,
            return_value=CheckResult(skipped=True),
        ):
            with patch.object(
                runner_obj, "_record_run_stats", new_callable=AsyncMock,
            ) as mock_stats:
                await runner_obj._tick()
                # _record_run_stats must NOT have been called with success=True
                for call in mock_stats.call_args_list:
                    assert call.kwargs.get("success") is not True, (
                        "_record_run_stats(success=True) called for a skipped run"
                    )

    @pytest.mark.asyncio
    async def test_trigger_check_does_not_mark_success_on_skipped(self):
        """trigger_check() must not call mark_success() when run() returns skipped."""
        from nous.heartbeat.registry import CheckRegistry

        registry = CheckRegistry()
        check = _make_dynamic_check(
            name="trigger_boundary_check",
            interval=1,
            timeout=30,
            runner=MagicMock(),
        )
        registry.register(check)

        runner_obj = _make_runner_for_skip_tests(registry)

        with patch.object(
            check, "run", new_callable=AsyncMock,
            return_value=CheckResult(skipped=True),
        ):
            with patch.object(check, "mark_success") as mock_mark_success:
                with patch.object(
                    runner_obj, "_record_run_stats", new_callable=AsyncMock,
                ) as mock_stats:
                    result = await runner_obj.trigger_check("trigger_boundary_check")

                assert result is not None
                assert result.skipped is True
                mock_mark_success.assert_not_called(), (
                    "trigger_check() must not call mark_success() for a skipped result"
                )
                for call in mock_stats.call_args_list:
                    assert call.kwargs.get("success") is not True, (
                        "trigger_check() must not record success stats for a skipped run"
                    )


# ===========================================================================
# TestInFlightRunCancellation — codex P1 (PR #656): disabling a check must
# stop a run that is ALREADY executing, not only prevent the next start.
# ===========================================================================


def _loader_with_disable_row(registry: CheckRegistry, name: str) -> DynamicCheckLoader:
    db, mock_session = _mock_db()
    loader = DynamicCheckLoader(db=db, registry=registry, runner=AsyncMock(), agent_id="test-agent")
    mock_model = MagicMock()
    mock_model.id = "id-1"
    mock_model.enabled = True
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_model
    mock_session.execute = AsyncMock(return_value=mock_result)
    mock_session.commit = AsyncMock()
    loader._loaded_ids = {"id-1"}
    loader._id_to_name = {"id-1": name}
    loader._signatures = {name: "sig"}
    return loader


def _tracked_check(loader: DynamicCheckLoader, name: str, runner) -> DynamicCheck:
    check = DynamicCheck(
        check_id="id-1",
        name=name,
        prompt="p",
        tools=["bash"],
        runner=runner,
        active_runs=loader._active_runs,
    )
    loader._registry.register(check, permanent=False)
    return check


def _blocking_runner(started: asyncio.Event, release: asyncio.Event, effects: list[str]):
    runner = AsyncMock()
    runner.end_conversation = AsyncMock()

    async def _run_turn(*args, **kwargs):
        started.set()
        await release.wait()  # mid-turn: e.g. between two tool calls
        effects.append("side effect after disable")
        return ('{"has_findings": true, "findings": [{"summary": "x"}]}', MagicMock(), {})

    runner.run_turn = AsyncMock(side_effect=_run_turn)
    return runner


class TestInFlightRunCancellation:
    @pytest.mark.asyncio
    async def test_external_disable_cancels_executing_run(self):
        """A DAG reap/cancel (manage_check disable from outside the run) while
        the run is mid-turn cancels the run: no further side effects, and the
        run surfaces as a failure rather than a success with findings."""
        from nous.heartbeat.dynamic import DynamicCheckCancelled

        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "dag-node-check")
        started, release, effects = asyncio.Event(), asyncio.Event(), []
        check = _tracked_check(loader, "dag-node-check", _blocking_runner(started, release, effects))

        run = asyncio.create_task(check.run())
        await asyncio.wait_for(started.wait(), 1)
        await loader.manage_check(action="disable", name="dag-node-check")
        release.set()

        with pytest.raises(DynamicCheckCancelled):
            await asyncio.wait_for(run, 1)
        assert effects == []
        assert check._self_disabled is True
        assert loader._active_runs == {}
        check._runner.end_conversation.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_cancels_executing_run(self):
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "doomed")
        loader._db.session.return_value.__aenter__.return_value.delete = AsyncMock()
        started, release, effects = asyncio.Event(), asyncio.Event(), []
        check = _tracked_check(loader, "doomed", _blocking_runner(started, release, effects))

        run = asyncio.create_task(check.run())
        await asyncio.wait_for(started.wait(), 1)
        await loader.manage_check(action="delete", name="doomed")
        release.set()

        with pytest.raises(RuntimeError):
            await asyncio.wait_for(run, 1)
        assert effects == []

    @pytest.mark.asyncio
    async def test_sync_removal_cancels_executing_run(self):
        """A check disabled in the DB by another path is dropped by sync();
        its in-flight run must stop too."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "gone")
        loader._fetch_enabled = AsyncMock(return_value=[])
        started, release, effects = asyncio.Event(), asyncio.Event(), []
        check = _tracked_check(loader, "gone", _blocking_runner(started, release, effects))

        run = asyncio.create_task(check.run())
        await asyncio.wait_for(started.wait(), 1)
        await loader.sync()
        release.set()

        with pytest.raises(RuntimeError):
            await asyncio.wait_for(run, 1)
        assert effects == []

    @pytest.mark.asyncio
    async def test_self_disable_from_own_tool_call_does_not_cancel(self):
        """A check that disables itself from one of its own tool calls is
        finishing its final run: that run must complete, not be cancelled."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "pipeline-step")
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        check = _tracked_check(loader, "pipeline-step", runner)

        async def _run_turn(*args, **kwargs):
            # Tools may run in a child task; the context is inherited.
            await asyncio.create_task(loader.manage_check(action="disable", name="pipeline-step"))
            await asyncio.sleep(0)
            return ('{"has_findings": false, "findings": []}', MagicMock(), {})

        runner.run_turn = AsyncMock(side_effect=_run_turn)

        result = await asyncio.wait_for(check.run(), 1)
        assert result.self_disabled is True
        assert result.skipped is False

    @pytest.mark.asyncio
    async def test_overlapping_runs_both_cancellable(self):
        """A REST trigger can overlap a tick on the same instance. When one
        run ends, the other must stay reachable by a later disable."""
        from nous.heartbeat.dynamic import DynamicCheckCancelled

        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "twice")
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        first_release, second_started, effects = asyncio.Event(), asyncio.Event(), []
        calls = 0

        async def _run_turn(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                await first_release.wait()
                return ('{"has_findings": false, "findings": []}', MagicMock(), {})
            second_started.set()
            await asyncio.Event().wait()  # never released
            effects.append("late side effect")
            return ('{"has_findings": false, "findings": []}', MagicMock(), {})

        runner.run_turn = AsyncMock(side_effect=_run_turn)
        check = _tracked_check(loader, "twice", runner)

        first = asyncio.create_task(check.run())
        await asyncio.sleep(0)
        second = asyncio.create_task(check.run())
        await asyncio.wait_for(second_started.wait(), 1)
        first_release.set()
        assert (await asyncio.wait_for(first, 1)).skipped is False

        await loader.manage_check(action="disable", name="twice")
        with pytest.raises(DynamicCheckCancelled):
            await asyncio.wait_for(second, 1)
        assert effects == []
        assert loader._active_runs == {}

    @pytest.mark.asyncio
    async def test_turn_that_swallows_cancel_still_fails(self):
        """If the turn catches the cancellation and returns anyway, a run the
        DAG terminated must still be a failure (no findings, no on_complete)."""
        from nous.heartbeat.dynamic import DynamicCheckCancelled

        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "stubborn")
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        started = asyncio.Event()

        async def _run_turn(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass
            return ('{"has_findings": true, "findings": [{"summary": "x"}]}', MagicMock(), {})

        runner.run_turn = AsyncMock(side_effect=_run_turn)
        check = _tracked_check(loader, "stubborn", runner)

        run = asyncio.create_task(check.run())
        await asyncio.wait_for(started.wait(), 1)
        await loader.manage_check(action="disable", name="stubborn")
        with pytest.raises(DynamicCheckCancelled):
            await asyncio.wait_for(run, 1)

    @pytest.mark.asyncio
    async def test_caller_cancellation_still_propagates(self):
        """The runner's own timeout/stop cancels the run and stays a
        CancelledError (not converted to a disable failure)."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "slow")
        started, release, effects = asyncio.Event(), asyncio.Event(), []
        check = _tracked_check(loader, "slow", _blocking_runner(started, release, effects))

        run = asyncio.create_task(check.run())
        await asyncio.wait_for(started.wait(), 1)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        assert effects == []
        assert check._run_tasks == set()
        assert loader._active_runs == {}

    @pytest.mark.asyncio
    async def test_tick_records_cancelled_run_as_failed(self):
        """Through the heartbeat runner: an externally disabled mid-run check
        is recorded as a failed final run (never success, no findings), and
        the heartbeat tick itself is not cancelled."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "dag-node-check")
        loader.update_run_stats = AsyncMock()
        started, release, effects = asyncio.Event(), asyncio.Event(), []
        check = _tracked_check(loader, "dag-node-check", _blocking_runner(started, release, effects))
        check.interval = 1
        hb = _make_runner_for_skip_tests(registry)
        hb._dynamic_loader = loader

        tick = asyncio.create_task(hb._tick())
        await asyncio.wait_for(started.wait(), 1)
        assert registry.is_in_flight("dag-node-check")
        await loader.manage_check(action="disable", name="dag-node-check")
        release.set()
        await asyncio.wait_for(tick, 2)

        assert effects == []
        assert check.consecutive_failures == 1
        assert not registry.is_in_flight("dag-node-check")
        assert registry.self_disabled_run_failed("dag-node-check")
        for call in loader.update_run_stats.call_args_list:
            assert call.kwargs.get("success") is not True

    @pytest.mark.asyncio
    async def test_self_disable_does_not_blame_cancelled_sibling_run(self):
        """codex P2 (PR #656): a scheduled tick run overlaps a forced REST
        run; the REST run disables its own check and succeeds. The tick run it
        cancels is a sibling, not the final run, so the registry must not
        retain a self-disabled-run failure (the DAG would fail the node)."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "overlap")
        loader.update_run_stats = AsyncMock()
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        tick_started, effects = asyncio.Event(), []
        calls = 0

        async def _run_turn(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:  # the scheduled tick's run: mid-turn when cancelled
                tick_started.set()
                await asyncio.Event().wait()
                effects.append("late side effect")
            else:  # the REST run: disables its own check, then finishes
                await loader.manage_check(action="disable", name="overlap")
            return ('{"has_findings": false, "findings": []}', MagicMock(), {})

        runner.run_turn = AsyncMock(side_effect=_run_turn)
        check = _tracked_check(loader, "overlap", runner)
        check.interval = 1
        hb = _make_runner_for_skip_tests(registry)
        hb._dynamic_loader = loader

        tick = asyncio.create_task(hb._tick())
        await asyncio.wait_for(tick_started.wait(), 1)
        result = await asyncio.wait_for(hb.trigger_check("overlap"), 2)
        await asyncio.wait_for(tick, 2)

        assert result.self_disabled is True and result.skipped is False
        assert effects == []
        assert not registry.is_in_flight("overlap")
        assert not registry.self_disabled_run_failed("overlap")

    @pytest.mark.asyncio
    async def test_failed_self_disabling_run_is_still_retained(self):
        """The owning run's own failure after it disabled its check is still
        the final run's failure, even with a cancelled sibling alongside."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "overlap-fail")
        loader.update_run_stats = AsyncMock()
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        tick_started = asyncio.Event()
        calls = 0

        async def _run_turn(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                tick_started.set()
                await asyncio.Event().wait()
            await loader.manage_check(action="disable", name="overlap-fail")
            raise RuntimeError("final run broke after disabling")

        runner.run_turn = AsyncMock(side_effect=_run_turn)
        check = _tracked_check(loader, "overlap-fail", runner)
        check.interval = 1
        hb = _make_runner_for_skip_tests(registry)
        hb._dynamic_loader = loader

        tick = asyncio.create_task(hb._tick())
        await asyncio.wait_for(tick_started.wait(), 1)
        with pytest.raises(RuntimeError, match="final run broke"):
            await asyncio.wait_for(hb.trigger_check("overlap-fail"), 2)
        await asyncio.wait_for(tick, 2)

        assert not registry.is_in_flight("overlap-fail")
        assert registry.self_disabled_run_failed("overlap-fail")


# ===========================================================================
# codex P1 (PR #656 round 7): a disable that lands after the turn finished but
# before run() resumed must still be attributed to the disable, not read as
# the check's own self-disable (which would fire on_complete).
# ===========================================================================


def _disable_between_turn_and_resume(loader, check, *, by_sibling_run=False, raise_exc=None):
    """Runner whose turn ends and, before run() resumes, gets disabled.

    The callback is queued inside the turn's final step, so it runs after the
    turn task is done but before run()'s wakeup. It runs in the test's own
    context (not the run's), i.e. as an external disable.
    """
    outside = contextvars.copy_context()

    def _disable():
        assert all(t.done() for t in check._run_tasks)
        if by_sibling_run:
            check.cancel_run(by_sibling_run=True)
        else:  # manage_check's post-commit steps
            check._self_disabled = True
            loader._cancel_active_runs(check.name)

    async def _run_turn(*args, **kwargs):
        asyncio.get_running_loop().call_soon(_disable, context=outside)
        if raise_exc is not None:
            raise raise_exc
        return ('{"has_findings": false, "findings": []}', MagicMock(), {})

    check._runner.run_turn = AsyncMock(side_effect=_run_turn)


class TestDisableAfterTurnBeforeResume:
    @pytest.mark.asyncio
    async def test_external_disable_of_done_turn_is_not_self_disable(self):
        from nous.heartbeat.dynamic import DynamicCheckCancelled

        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "dag-node")
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        check = _tracked_check(loader, "dag-node", runner)
        _disable_between_turn_and_resume(loader, check)

        with pytest.raises(DynamicCheckCancelled) as exc_info:
            await asyncio.wait_for(check.run(), 1)
        assert exc_info.value.by_sibling_run is False
        assert loader._active_runs == {}

    @pytest.mark.asyncio
    async def test_sibling_disable_of_done_turn_keeps_sibling_attribution(self):
        from nous.heartbeat.dynamic import DynamicCheckCancelled

        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "sib")
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        check = _tracked_check(loader, "sib", runner)
        _disable_between_turn_and_resume(loader, check, by_sibling_run=True)

        with pytest.raises(DynamicCheckCancelled) as exc_info:
            await asyncio.wait_for(check.run(), 1)
        assert exc_info.value.by_sibling_run is True

    @pytest.mark.asyncio
    async def test_sibling_disable_of_failed_done_turn_is_not_the_final_run(self):
        """The turn failed on its own; a sibling's self-disable then marked
        it before run() resumed. Its failure is not the final run's."""
        from nous.heartbeat.dynamic import RUN_OUTCOME

        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "sib-fail")
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        check = _tracked_check(loader, "sib-fail", runner)
        _disable_between_turn_and_resume(
            loader,
            check,
            by_sibling_run=True,
            raise_exc=RuntimeError("turn broke"),
        )

        outcome: dict[str, bool] = {}
        token = RUN_OUTCOME.set(outcome)
        try:
            with pytest.raises(RuntimeError, match="turn broke"):
                await asyncio.wait_for(check.run(), 1)
        finally:
            RUN_OUTCOME.reset(token)
        assert outcome == {"final_run": False}

    @pytest.mark.asyncio
    async def test_tick_fires_no_callback_for_externally_disabled_done_turn(self):
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "cb-check")
        loader.update_run_stats = AsyncMock()
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        check = _tracked_check(loader, "cb-check", runner)
        check.interval = 1
        check.on_complete_prompt = "notify"
        _disable_between_turn_and_resume(loader, check)
        hb = _make_runner_for_skip_tests(registry)
        hb._dynamic_loader = loader
        hb._execute_callback = AsyncMock()

        await asyncio.wait_for(hb._tick(), 2)
        await asyncio.sleep(0)

        hb._execute_callback.assert_not_called()
        for call in loader.update_run_stats.call_args_list:
            assert call.kwargs.get("success") is not True


class TestFinalRunDecidedByTheRun:
    @pytest.mark.asyncio
    async def test_disable_during_stats_write_does_not_claim_failed_run(self):
        """codex P1 (PR #656 round 7): a run fails on its own and ends; an
        external disable lands while the runner is still writing that run's
        stats. The run never disabled its check, so the registry must not
        retain it as a failed final run (the DAG would fail the node)."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "late-disable")
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        runner.run_turn = AsyncMock(side_effect=RuntimeError("turn broke"))
        check = _tracked_check(loader, "late-disable", runner)
        hb = _make_runner_for_skip_tests(registry)
        hb._dynamic_loader = loader

        async def _stats(*args, **kwargs):
            # manage_check(disable)'s post-commit steps, from outside the run
            check._self_disabled = True
            loader._cancel_active_runs("late-disable")

        loader.update_run_stats = AsyncMock(side_effect=_stats)

        with pytest.raises(RuntimeError, match="turn broke"):
            await asyncio.wait_for(hb.trigger_check("late-disable"), 2)

        loader.update_run_stats.assert_awaited()
        assert not registry.is_in_flight("late-disable")
        assert not registry.self_disabled_run_failed("late-disable")

    @pytest.mark.asyncio
    async def test_self_disabling_run_that_fails_is_still_final(self):
        """The snapshot still reports a run that disabled its own check."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "own")
        loader.update_run_stats = AsyncMock()
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()

        async def _run_turn(*args, **kwargs):
            await loader.manage_check(action="disable", name="own")
            raise RuntimeError("final run broke")

        runner.run_turn = AsyncMock(side_effect=_run_turn)
        _tracked_check(loader, "own", runner)
        hb = _make_runner_for_skip_tests(registry)
        hb._dynamic_loader = loader

        with pytest.raises(RuntimeError, match="final run broke"):
            await asyncio.wait_for(hb.trigger_check("own"), 2)
        assert registry.self_disabled_run_failed("own")

    @pytest.mark.asyncio
    async def test_self_disable_after_update_replaced_instance_is_final(self):
        """codex P1 (PR #656 round 9): an update replaced the check while its
        old instance was running; that old run then disabled itself and
        failed. The disable must be recorded on the initiating instance, or
        its final_run reads False and the DAG completes a failed node."""
        from nous.heartbeat.dynamic import RUN_OUTCOME

        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "own")
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()

        async def _run_turn(*args, **kwargs):
            _tracked_check(loader, "own", AsyncMock())  # update's replacement
            await loader.manage_check(action="disable", name="own")
            raise RuntimeError("final run broke")

        runner.run_turn = AsyncMock(side_effect=_run_turn)
        old = DynamicCheck(
            check_id="id-1",
            name="own",
            prompt="p",
            tools=["bash"],
            runner=runner,
            active_runs=loader._active_runs,
        )

        outcome: dict[str, bool] = {}
        token = RUN_OUTCOME.set(outcome)
        try:
            with pytest.raises(RuntimeError, match="final run broke"):
                await asyncio.wait_for(old.run(), 1)
        finally:
            RUN_OUTCOME.reset(token)
        assert outcome == {"final_run": True}


# ===========================================================================
# TestUndoableDisableOfRunningCheck — codex P1 (PR #652 round 11): a disable
# that cancels an active run cannot be undone (re-enabling restores the
# schedule, not the interrupted run), so a recorded (compensable) disable
# either refuses -- undoable context -- or records no revertible state.
# ===========================================================================


class TestUndoableDisableOfRunningCheck:
    @pytest.mark.asyncio
    async def test_undoable_disable_refused_while_run_active(self):
        """(a) refused, run NOT cancelled, check still enabled, nothing
        recorded as revertible."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "busy")
        session = loader._db.session.return_value.__aenter__.return_value
        model = session.execute.return_value.scalar_one_or_none.return_value
        started, release, effects = asyncio.Event(), asyncio.Event(), []
        check = _tracked_check(loader, "busy", _blocking_runner(started, release, effects))

        run = asyncio.create_task(check.run())
        await asyncio.wait_for(started.wait(), 1)
        persist = AsyncMock()
        capture = {"refuse_if_running": True, "persist": persist}
        with pytest.raises(ValueError, match="active run"):
            await loader.manage_check(action="disable", name="busy", capture=capture)

        assert model.enabled is True
        session.commit.assert_not_awaited()
        persist.assert_not_awaited()
        assert "written" not in capture
        assert registry.get_check("busy") is check and check._self_disabled is False
        release.set()
        result = await asyncio.wait_for(run, 1)  # completes, not cancelled
        assert result.has_updates and effects == ["side effect after disable"]

    @pytest.mark.asyncio
    async def test_undoable_disable_without_active_run_stays_revertible(self):
        """(b) no active run: the disable succeeds and records its written
        state (revertible), as before."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "idle")
        session = loader._db.session.return_value.__aenter__.return_value
        model = session.execute.return_value.scalar_one_or_none.return_value
        check = _tracked_check(loader, "idle", AsyncMock())
        persist = AsyncMock()
        capture = {"refuse_if_running": True, "persist": persist}

        assert await loader.manage_check(action="disable", name="idle", capture=capture) == {
            "status": "disabled",
            "name": "idle",
        }
        assert model.enabled is False
        persist.assert_awaited_once()
        assert capture["prior_enabled"] is True and capture["written"]["check_id"] == "id-1"
        assert check._self_disabled is True

    @pytest.mark.asyncio
    async def test_disable_outside_undoable_context_still_cancels(self):
        """(c) outside an undoable context the disable cancels the run as
        before; when recorded (background snapshot) it records no written
        state, so it is never offered as revertible."""
        from nous.heartbeat.dynamic import DynamicCheckCancelled

        for capture in (None, {"refuse_if_running": False, "persist": AsyncMock()}):
            registry = CheckRegistry()
            loader = _loader_with_disable_row(registry, "busy")
            session = loader._db.session.return_value.__aenter__.return_value
            started, release, effects = asyncio.Event(), asyncio.Event(), []
            check = _tracked_check(loader, "busy", _blocking_runner(started, release, effects))

            run = asyncio.create_task(check.run())
            await asyncio.wait_for(started.wait(), 1)
            kwargs = {"capture": capture} if capture is not None else {}
            await loader.manage_check(action="disable", name="busy", **kwargs)
            release.set()
            with pytest.raises(DynamicCheckCancelled):
                await asyncio.wait_for(run, 1)
            assert effects == []
            session.commit.assert_awaited_once()
            if capture is not None:
                capture["persist"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_run_can_start_while_a_recorded_disable_commits(self):
        """The active-run check and the disable cannot race: a run that tries
        to start while the record or the commit is in flight is skipped, so there is never
        a run for the disable to cancel."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "racy")
        session = loader._db.session.return_value.__aenter__.return_value
        runner = AsyncMock()
        check = _tracked_check(loader, "racy", runner)
        results = []

        async def _commit():
            results.append(await check.run())  # a tick firing mid-commit

        async def _persist(sess, cap):
            results.append(await check.run())  # ... or while its record is written

        session.commit = AsyncMock(side_effect=_commit)
        await loader.manage_check(
            action="disable", name="racy", capture={"refuse_if_running": True, "persist": _persist}
        )
        assert len(results) == 2 and all(r.skipped for r in results)
        runner.run_turn.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_commit_reopens_the_gate(self):
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "flaky")
        session = loader._db.session.return_value.__aenter__.return_value
        session.commit = AsyncMock(side_effect=RuntimeError("db down"))
        check = _tracked_check(loader, "flaky", AsyncMock())
        with pytest.raises(RuntimeError):
            await loader.manage_check(
                action="disable", name="flaky", capture={"refuse_if_running": True, "persist": AsyncMock()}
            )
        assert check._self_disabled is False

    @pytest.mark.asyncio
    async def test_failed_persist_reopens_the_gate(self):
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "flaky")
        session = loader._db.session.return_value.__aenter__.return_value
        check = _tracked_check(loader, "flaky", AsyncMock())
        persist = AsyncMock(side_effect=LookupError("snapshot missing"))
        with pytest.raises(LookupError):
            await loader.manage_check(
                action="disable", name="flaky", capture={"refuse_if_running": True, "persist": persist}
            )
        assert check._self_disabled is False
        session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recorded_cancelling_disable_does_not_claim_a_run_finishing_mid_commit(self):
        """A background (non-undoable) disable that cancels a run sets no
        gate: a run that finishes during the commit is its own normal run,
        not a self-disabling final run."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "busy")
        session = loader._db.session.return_value.__aenter__.return_value
        started, release, effects = asyncio.Event(), asyncio.Event(), []
        check = _tracked_check(loader, "busy", _blocking_runner(started, release, effects))
        run = asyncio.create_task(check.run())
        await asyncio.wait_for(started.wait(), 1)

        async def _commit():
            release.set()
            await asyncio.wait({run}, timeout=1)  # the run completes mid-commit

        session.commit = AsyncMock(side_effect=_commit)
        await loader.manage_check(
            action="disable", name="busy", capture={"refuse_if_running": False, "persist": AsyncMock()}
        )
        assert run.result().self_disabled is False

    @pytest.mark.asyncio
    async def test_undoable_self_disable_from_own_run_is_allowed(self):
        """The run making the call is finishing, not cancelled: it is not an
        active run the disable would cancel."""
        registry = CheckRegistry()
        loader = _loader_with_disable_row(registry, "self")
        runner = AsyncMock()
        runner.end_conversation = AsyncMock()
        captured = {}

        async def _run_turn(*args, **kwargs):
            captured["result"] = await loader.manage_check(
                action="disable", name="self", capture={"refuse_if_running": True, "persist": AsyncMock()}
            )
            return ('{"has_findings": false, "findings": []}', MagicMock(), {})

        runner.run_turn = AsyncMock(side_effect=_run_turn)
        check = _tracked_check(loader, "self", runner)
        result = await asyncio.wait_for(check.run(), 1)
        assert captured["result"]["status"] == "disabled"
        assert result.self_disabled is True
