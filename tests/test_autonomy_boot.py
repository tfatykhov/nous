"""F115: the autonomy settings through the real ``create_components``: when the saved settings cannot be read at start,
background work is held from every tool until a read in the background succeeds, and a tool the owner switched off is
never offered in between (real Postgres)."""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import text

import nous.main as main
from nous.api.autonomy_routes import setting_row
from nous.api.execution_context import ExecutionContext
from nous.autonomy import registry, tool_guard
from nous.autonomy import store as store_module
from nous.autonomy.registry import Setting
from nous.autonomy.tool_guard import HARNESS_TOOLS
from nous.config import shared_settings
from tests.test_autonomy_store import _RaisesAtCommit

pytestmark = pytest.mark.postgres_only

DENIED = "read_file"
RESTART = "decision_sweep_interval"  # DecisionReviewer.start copies it into its sweep loop


def _restart_row(monkeypatch: pytest.MonkeyPatch) -> Setting:
    """The restart row of ``RESTART``, registered for the test when the registry has none."""
    row = registry.setting_by_key(RESTART)
    if row is None:
        row = Setting(RESTART, "Time between decision reviews", "seconds", 60, 86400, applies="restart")
        monkeypatch.setattr(registry, "SETTINGS", (*registry.SETTINGS, row))
    assert row.applies == "restart"
    return row


def _seed_restart(agent_id: str, value: int) -> tuple[tuple[str, dict], ...]:
    """A saved restart row with its matching record, as the store writes them."""
    return (
        (
            "INSERT INTO nous_system.autonomy_settings (agent_id, key, value, updated_by) "
            "VALUES (:a, :k, CAST(:v AS jsonb), 'owner')",
            {"a": agent_id, "k": RESTART, "v": str(value)},
        ),
        (
            "INSERT INTO nous_system.autonomy_settings_log (agent_id, key, old_value, new_value, actor) "
            "VALUES (:a, :k, NULL, CAST(:v AS jsonb), 'owner')",
            {"a": agent_id, "k": RESTART, "v": str(value)},
        ),
    )


def _run(scenario: Callable[[], Awaitable[None]], seconds: float = 120.0) -> None:
    """Run a scenario on an event loop and a thread of its own, so a loop that ignores its cancellation fails one
    test instead of hanging the session."""
    raised: list[BaseException] = []

    def target() -> None:
        try:
            asyncio.run(scenario())
        except BaseException as exc:  # noqa: BLE001 - raised again below, in the test's own thread
            raised.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        pytest.fail(f"the scenario had not finished after {seconds:.0f}s")
    if raised:
        raise raised[0]


def _settings(agent_id: str) -> Any:
    from nous.config import Settings

    return Settings(
        _env_file=None,
        ANTHROPIC_API_KEY="test-key",
        agent_id=agent_id,
        heartbeat_enabled=False,
        subtask_enabled=False,
        schedule_enabled=False,
        dag_enabled=False,
        mcp_enabled=False,
        autonomy_settings_enabled=True,
        tool_guard_enabled=True,
        autonomy_ceilings="subtask_tool_call_limit=40",
        subtask_tool_call_limit=50,
    )


async def _sql(settings: Any, *statements: tuple[str, dict]) -> None:
    from nous.storage.database import Database

    database = Database(settings)
    await database.connect()
    try:
        async with database.session() as session:
            for statement, params in statements:
                await session.execute(text(statement), params)
            await session.commit()
    finally:
        await database.disconnect()


def _offered(components: dict) -> set[str]:
    runner = components["runner"]
    ctx = ExecutionContext(kind="scheduled", session_id="schedule-boot")
    return {
        t["name"] for t in runner._offered_tools(ctx, "task", is_subtask=True, tool_filter=None, refuse_active=False)
    }


async def _until_loaded(components: dict, seen: list[set[str]], seconds: float = 20.0) -> None:
    """Wait for the store to read its settings, recording the background turn's tools at each look."""
    store = components["autonomy"]
    deadline = asyncio.get_running_loop().time() + seconds
    while not store.loaded:
        seen.append(_offered(components))
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("the saved settings were not read again")
        await asyncio.sleep(0.02)
    seen.append(_offered(components))


def _boot_scenario(monkeypatch: pytest.MonkeyPatch, make_unreadable: str) -> None:
    agent_id = f"test-autonomy-boot-{uuid.uuid4().hex[:8]}"
    settings = _settings(agent_id)
    _restart_row(monkeypatch)

    async def already_migrated(engine: Any) -> None:
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO nous_system.agents (id, name, config) VALUES (:id, 'x', '{}')"), {"id": agent_id}
            )

    monkeypatch.setattr(main, "run_migrations", already_migrated)
    monkeypatch.setattr(store_module, "RETRY_FIRST_SECONDS", 0.2)
    calls = {"reads": 0}
    real_read = store_module.AutonomyStore._read
    # The retry waits for the test to look at the held start: on a slow runner it could finish before the look.
    retry_may_read = asyncio.Event()

    async def first_read_fails(self: Any) -> Any:
        calls["reads"] += 1
        if calls["reads"] == 1:
            raise ConnectionError("the first read fails")
        await retry_may_read.wait()
        return await real_read(self)

    if make_unreadable == "transient":
        monkeypatch.setattr(store_module.AutonomyStore, "_read", first_read_fails)

    async def scenario() -> None:
        await _sql(
            settings,
            (
                "INSERT INTO nous_system.tool_guard (agent_id, scope, tool, setting, updated_by) "
                "VALUES (:a, 'background', :t, 'denied', 'owner')",
                {"a": agent_id, "t": DENIED},
            ),
            (
                "INSERT INTO nous_system.autonomy_settings (agent_id, key, value, updated_by) "
                "VALUES (:a, 'max_turns', '40', 'owner')",
                {"a": agent_id},
            ),
            *_seed_restart(agent_id, 120),
        )
        moved = False
        components: dict | None = None
        try:
            if make_unreadable == "table":
                await _sql(settings, ("ALTER TABLE nous_system.tool_guard RENAME TO tool_guard_moved_aside", {}))
                moved = True
            components = await main.create_components(settings)
            assert shared_settings() is settings  # readers not handed it take it from here (Phase 0b)
            store = components["autonomy"]
            assert store.loaded is False
            guard = tool_guard.current()
            assert guard is not None and guard.hold_all
            # Every limit is the host's, lowered to its ceiling: the stored max_turns waits for the read.
            assert (settings.subtask_tool_call_limit, settings.max_turns) == (40, 10)
            seen: list[set[str]] = [_offered(components)]
            assert seen[0] <= HARNESS_TOOLS  # every tool held for background work
            if moved:
                await asyncio.sleep(0.5)  # a read in the background fails while the table is away
                assert not store.loaded
                await _sql(settings, ("ALTER TABLE nous_system.tool_guard_moved_aside RENAME TO tool_guard", {}))
                moved = False
            retry_may_read.set()
            await _until_loaded(components, seen)
            assert store.loaded and not tool_guard.current().hold_all
            assert tool_guard.current().denied == frozenset({DENIED})
            assert settings.max_turns == 40
            # mutant: the background read applies a restart row the components were built without
            assert getattr(settings, RESTART) == 3600 and store.restart_saved == {RESTART: 120}
            assert all(DENIED not in offered for offered in seen)
            assert len(seen[-1]) > 5 and DENIED not in seen[-1]
        finally:
            if moved:
                await _sql(settings, ("ALTER TABLE nous_system.tool_guard_moved_aside RENAME TO tool_guard", {}))
            if components is not None:
                await main.shutdown_components(components)
                assert shared_settings() is None  # cleared at shutdown
            await _sql(
                settings,
                ("DELETE FROM nous_system.tool_guard WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.autonomy_settings WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.autonomy_settings_log WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM heart.rubric_versions WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.agents WHERE id = :a", {"a": agent_id}),
            )
            tool_guard.install(None)

    _run(scenario)


def test_a_table_missing_at_start_holds_every_tool_until_it_is_read(monkeypatch):
    _boot_scenario(monkeypatch, "table")


def test_a_first_read_that_fails_holds_every_tool_until_the_next_read(monkeypatch):
    _boot_scenario(monkeypatch, "transient")


def test_a_locked_name_that_matches_no_registered_tool_is_named_at_start(monkeypatch, caplog):
    agent_id = f"test-autonomy-boot-{uuid.uuid4().hex[:8]}"
    settings = _settings(agent_id)
    object.__setattr__(settings, "autonomy_locked_tools", f"{DENIED},no_such_tool,mcp__notes__search")

    async def already_migrated(engine: Any) -> None:
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO nous_system.agents (id, name, config) VALUES (:id, 'x', '{}')"), {"id": agent_id}
            )

    monkeypatch.setattr(main, "run_migrations", already_migrated)
    caplog.set_level("WARNING", logger=store_module.__name__)

    async def scenario() -> None:
        components: dict | None = None
        try:
            components = await main.create_components(settings)
            assert components["dispatcher"].is_registered(DENIED)
            assert components["autonomy"].locked == frozenset({DENIED, "no_such_tool", "mcp__notes__search"})
            writer = components["autonomy"].sandbox._task  # F125: the sandbox's settings files
            assert writer is not None and not writer.done()
        finally:
            if components is not None:
                await main.shutdown_components(components)
                assert writer.done()
            await _sql(
                settings,
                ("DELETE FROM heart.rubric_versions WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.agents WHERE id = :a", {"a": agent_id}),
            )
            tool_guard.install(None)

    _run(scenario)
    said = [
        r.getMessage()
        for r in caplog.records
        if r.name == store_module.__name__ and "no registered tool" in r.getMessage()
    ]
    # Named after the tools were registered: the registered one is not named, and an MCP name may connect later.
    assert len(said) == 1 and "no_such_tool" in said[0]
    assert DENIED not in said[0] and "mcp__" not in said[0]


def test_a_restart_setting_reaches_its_component_at_start_and_a_later_save_waits_for_the_next(monkeypatch):
    """Settings to UI 2b, through the real create_components: a saved restart row is applied by the first load, before
    the decision reviewer copies it; a save after start changes neither the setting nor the component, the screen's
    row shows the saved value beside the running one, a repeat writes no second record, and a failed commit's
    read-back does not apply it."""
    agent_id = f"test-autonomy-boot-{uuid.uuid4().hex[:8]}"
    settings = _settings(agent_id)
    row = _restart_row(monkeypatch)

    async def already_migrated(engine: Any) -> None:
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO nous_system.agents (id, name, config) VALUES (:id, 'x', '{}')"), {"id": agent_id}
            )

    monkeypatch.setattr(main, "run_migrations", already_migrated)
    copied: list[int] = []

    async def sweep_loop(self: Any, interval: int) -> None:
        copied.append(interval)
        await asyncio.Event().wait()

    from nous.handlers.decision_reviewer import DecisionReviewer

    monkeypatch.setattr(DecisionReviewer, "_sweep_loop", sweep_loop)

    async def records() -> int:
        from nous.storage.database import Database

        database = Database(settings)
        await database.connect()
        try:
            async with database.session() as session:
                return (
                    await session.execute(
                        text("SELECT count(*) FROM nous_system.autonomy_settings_log WHERE agent_id = :a AND key = :k"),
                        {"a": agent_id, "k": RESTART},
                    )
                ).scalar_one()
        finally:
            await database.disconnect()

    async def scenario() -> None:
        await _sql(settings, *_seed_restart(agent_id, 120))
        components: dict | None = None
        try:
            components = await main.create_components(settings)
            store = components["autonomy"]
            await asyncio.sleep(0)  # the sweep task's first step
            # mutant: the first load skips restart rows (the component starts with the server's value)
            assert copied == [120] and getattr(settings, RESTART) == 120
            shown = setting_row(store, row, None)
            assert (shown["value"], shown["running"], shown["source"]) == (120, 120, "here")
            # mutant: a save after start sets the restart key in place
            assert await store.set_setting(RESTART, 300, "owner") is True
            assert getattr(settings, RESTART) == 120 and copied == [120]
            shown = setting_row(store, row, None)
            assert (shown["value"], shown["running"], shown["source"]) == (300, 120, "here")
            # mutant: the repeat check reads the running value, so the same save writes a second record
            assert await store.set_setting(RESTART, 300, "owner") is False
            assert await records() == 2
            # mutant: the read-back after a failed commit applies what it read back
            real_db = store._db
            store._db = _RaisesAtCommit(real_db, landed=True)
            try:
                with pytest.raises(ConnectionError):
                    await store.set_setting(RESTART, 900, "owner")
            finally:
                store._db = real_db
            assert getattr(settings, RESTART) == 120 and store.restart_saved == {RESTART: 900}
            # a reset after start: the server's value is saved for the next start, the running one stays
            assert await store.clear_setting(RESTART, "owner") is True
            shown = setting_row(store, row, None)
            assert (shown["value"], shown["running"], shown["source"]) == (3600, 120, "default")
        finally:
            if components is not None:
                await main.shutdown_components(components)
            await _sql(
                settings,
                ("DELETE FROM nous_system.autonomy_settings WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.autonomy_settings_log WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM heart.rubric_versions WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.agents WHERE id = :a", {"a": agent_id}),
            )
            tool_guard.install(None)

    _run(scenario)
