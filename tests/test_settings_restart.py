"""Settings to UI 2b: restart rows in the store (real Postgres). A setting registered ``applies="restart"`` is set in
place only by the first load; after it every path that writes or reads back a setting (a save, a reset, undo, the
background read, a failed commit's read-back) changes only ``restart_saved``, the value for the next start. Each test
names the mutant it kills. Only names and plain values are asserted. The boot test (``test_autonomy_boot.py``) runs
the same rules through the real ``create_components``."""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from sqlalchemy import delete

from nous.api.autonomy_routes import setting_row
from nous.autonomy import registry
from nous.autonomy import store as store_module
from nous.autonomy.registry import Setting
from nous.autonomy.store import IGNORED_TEXT, AutonomyRefused, AutonomyStore, apply_stored_settings
from nous.config import Settings
from nous.storage.models import AutonomySetting, AutonomySettingLog
from tests.test_autonomy_store import _RaisesAtCommit
from tests.test_settings_store import _args, _insert, _log, _rows, _store

pytestmark = pytest.mark.postgres_only

RESTART = "decision_sweep_interval"  # host 3600
OTHER = "admission_threshold"  # host 0.55
LIVE = "mmr_enabled"  # host False
ROWS = (
    Setting(RESTART, "Time between decision reviews", "seconds", 60, 86400, applies="restart"),
    Setting(OTHER, "Score a fact needs to be kept", "", 0.0, 1.0, applies="restart"),
    Setting(LIVE, "Spread out similar results"),
)


@pytest.fixture
def agent_id() -> str:
    return f"test-settings-restart-{uuid.uuid4().hex[:12]}"


@pytest_asyncio.fixture
async def cleanup(db, agent_id: str):
    yield
    async with db.session() as session:
        for model in (AutonomySetting, AutonomySettingLog):
            await session.execute(delete(model).where(model.agent_id == agent_id))
        await session.commit()


@pytest.fixture(autouse=True)
def restart_rows(monkeypatch):
    monkeypatch.setattr(registry, "SETTINGS", ROWS)


def _row(store: AutonomyStore, key: str = RESTART) -> tuple:
    shown = setting_row(store, registry.setting_by_key(key), None)
    return shown["value"], shown["running"], shown["source"]


async def test_the_first_load_applies_a_saved_restart_row(db, agent_id, cleanup):
    # mutant: restart rows skipped by the first load, or restart_saved left empty by it (value != running on screen)
    await _insert(db, agent_id, RESTART, 120, logged=120)
    settings, store = await _store(db, agent_id)
    assert store.started is True and getattr(settings, RESTART) == 120
    assert store.restart_saved == {RESTART: 120} and _row(store) == (120, 120, "here")
    assert setting_row(store, registry.setting_by_key(LIVE), None)["running"] is None  # a live row has none


async def test_a_save_after_start_is_saved_for_the_next_start_only(db, agent_id, cleanup):
    # mutant: _write_setting sets a restart key in place, or the repeat check compares with the running value
    settings, store = await _store(db, agent_id)
    assert await store.set_setting(RESTART, 300, "owner") is True
    assert getattr(settings, RESTART) == 3600 and store.settings_owner == {}
    assert _row(store) == (300, 3600, "here") and store.saved == {RESTART: 300}
    assert await store.set_setting(RESTART, 300, "owner") is False
    assert await store.set_setting(RESTART, 600, "owner") is True
    assert await _log(db, agent_id) == [(RESTART, None, 300), (RESTART, 300, 600)]
    assert await _rows(db, agent_id) == {RESTART: 600}


async def test_a_reset_after_start_leaves_the_running_value(db, agent_id, cleanup):
    # mutant: a reset sets the server's value in place, or its no-op check looks at the applied map
    await _insert(db, agent_id, RESTART, 120, logged=120)
    settings, store = await _store(db, agent_id)
    assert await store.clear_setting(RESTART, "owner") is True
    assert getattr(settings, RESTART) == 120 and _row(store) == (3600, 120, "default")
    assert await _rows(db, agent_id) == {} and await store.clear_setting(RESTART, "owner") is False
    assert (await _log(db, agent_id))[-1] == (RESTART, 120, None)


async def test_undo_of_a_restart_change_is_saved_for_the_next_start(db, agent_id, cleanup):
    # mutant: undo goes around the restart branch
    await _insert(db, agent_id, RESTART, 120, logged=120)
    settings, store = await _store(db, agent_id)
    await store.set_setting(RESTART, 300, "owner")
    newest = (await store.changes(kind="settings"))[0]
    assert await store.undo(newest.id, "owner") is True
    assert getattr(settings, RESTART) == 120 and store.restart_saved == {RESTART: 120}


async def test_a_live_save_is_checked_with_the_restart_values_saved_since_start(db, agent_id, cleanup):
    # mutant: the candidate built from the applied values only (a restart value saved since start left out), so a
    # cross rule between a live key and a restart one would be judged against the running value
    args = _args(agent_id)
    seen: list[dict] = []

    def candidate(overrides):
        seen.append(dict(overrides))
        return Settings(**{**args, **overrides})

    settings = Settings(**args)
    store = AutonomyStore(db, settings, make_candidate=candidate)
    await store.load()
    await store.set_setting(RESTART, 300, "owner")
    await store.set_setting(LIVE, True, "owner")
    assert seen[-1] == {RESTART: 300, LIVE: True}


async def test_the_background_read_saves_restart_rows_and_applies_live_ones(db, agent_id, cleanup, monkeypatch, caplog):
    # mutant: _read_again (after a first read that failed) applies a restart row the components were built without
    caplog.set_level(logging.WARNING, logger=store_module.__name__)
    await _insert(db, agent_id, RESTART, 120, logged=120)
    await _insert(db, agent_id, LIVE, True, logged=True)
    real_sleep = asyncio.sleep

    async def no_wait(delay: float) -> None:
        await real_sleep(0)

    class FlakyDatabase:
        def __init__(self) -> None:
            self.tries = 0

        @asynccontextmanager
        async def session(self):
            self.tries += 1
            if self.tries <= 1:
                raise ConnectionError("not yet")
            async with db.session() as session:
                yield session

    args = _args(agent_id)
    settings = Settings(**args)
    store = AutonomyStore(FlakyDatabase(), settings, make_candidate=lambda over: Settings(**{**args, **over}))
    monkeypatch.setattr(store_module, "_sleep", no_wait)
    await store.load()
    assert store.started is True and not store.loaded
    try:
        for _ in range(200):
            if store.loaded:
                break
            await real_sleep(0.01)
        assert store.loaded
        assert getattr(settings, RESTART) == 3600 and settings.mmr_enabled is True
        assert store.restart_saved == {RESTART: 120} and _row(store) == (120, 3600, "here")
    finally:
        await store.close()
    said = [r.getMessage() for r in caplog.records if "apply after a restart" in r.getMessage()]
    assert len(said) == 1 and RESTART in said[0]


async def test_a_failed_commit_of_a_restart_key_is_read_back_without_applying_it(db, agent_id, cleanup):
    # mutant: the read-back after a failed commit (the row landed) sets the restart key in place
    settings, store = await _store(db, agent_id)
    store._db = _RaisesAtCommit(db, landed=True)
    with pytest.raises(ConnectionError):
        await store.set_setting(RESTART, 300, "owner")
    assert store.loaded and getattr(settings, RESTART) == 3600 and store.restart_saved == {RESTART: 300}


async def test_a_read_back_with_no_row_leaves_the_running_restart_value(db, agent_id, cleanup):
    # mutant: the read-back with no row sends the restart key back to the server's value in place
    await _insert(db, agent_id, RESTART, 120, logged=120)
    settings, store = await _store(db, agent_id)
    async with db.session() as session:
        await session.execute(delete(AutonomySetting).where(AutonomySetting.agent_id == agent_id))
        await session.commit()
    store._db = _RaisesAtCommit(db, landed=False)
    with pytest.raises(ConnectionError):
        await store.set_setting(RESTART, 300, "owner")
    assert getattr(settings, RESTART) == 120 and store.restart_saved == {}


async def test_a_failed_commit_of_another_key_keeps_every_restart_value_saved_since_start(db, agent_id, cleanup):
    # mutant: the read-back rebuilds from the applied values only, dropping the restart values saved since start
    settings, store = await _store(db, agent_id)
    await store.set_setting(OTHER, 0.7, "owner")
    store._db = _RaisesAtCommit(db, landed=True)
    with pytest.raises(ConnectionError):
        await store.set_setting(LIVE, True, "owner")
    assert settings.mmr_enabled is True and settings.admission_threshold == 0.55
    assert store.restart_saved == {OTHER: 0.7} and store.setting_source(OTHER) == "here"


def test_a_hook_is_refused_for_a_restart_key():
    # mutant: on_apply takes a restart key (the hook would never run, since the key is not set in place after start)
    store = AutonomyStore(None, Settings(_env_file=None))
    with pytest.raises(AssertionError):
        store.on_apply(RESTART, lambda settings, old, new: None)
    store.on_apply(LIVE, lambda settings, old, new: None)


async def test_the_evals_apply_restart_rows_as_a_first_start_does(db, agent_id, cleanup):
    # mutant: apply_stored_settings (a store that never started) treats restart rows as saved for later
    await _insert(db, agent_id, RESTART, 120, logged=120)
    settings = Settings(**_args(agent_id))
    assert await apply_stored_settings(db, agent_id, settings) == {RESTART: 120}
    assert getattr(settings, RESTART) == 120


async def test_with_the_kill_switch_a_restart_row_shows_the_hosts_value_and_only_resets(db, agent_id, cleanup):
    # mutant: the kill switch skipped for restart rows (the saved value applied at start or shown as the next one)
    await _insert(db, agent_id, RESTART, 120, logged=120)
    settings, store = await _store(db, agent_id, settings_overrides_ignored=True)
    assert getattr(settings, RESTART) == 3600 and store.restart_saved == {}
    assert _row(store) == (3600, 3600, "default")
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_setting(RESTART, 300, "owner")
    assert (refused.value.status, str(refused.value)) == (503, IGNORED_TEXT)
    assert await store.clear_setting(RESTART, "owner") is True
    assert await _rows(db, agent_id) == {} and getattr(settings, RESTART) == 3600
