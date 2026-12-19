"""Settings to UI, Phase 1b: the RuntimeConfig keys and the heartbeat fields as ``SETTINGS`` rows (real Postgres). The
store calls a component's ``on_apply`` hook after each set in place, writes the four RuntimeConfig keys to
``nous_system.config`` too (a rollback still reads them), and copies a value found there once, with a record. The admin
routes and ``PUT /heartbeat/config`` save through it while it is on. Each test names the mutant it kills. Only names
and plain values are asserted: no Settings object or dump is ever compared or printed."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import bindparam, delete, text

import nous.main as main
from nous import undo_journal
from nous.api.rest import CONFIG_ON_SETTINGS, create_app
from nous.autonomy import store as store_module
from nous.autonomy.registry import RUNTIME_CONFIG_KEYS
from nous.autonomy.store import COPIED, IGNORED_TEXT, NOT_LOADED_WRITE, AutonomyRefused, AutonomyStore
from nous.config import Settings
from nous.heartbeat.checks import HealthCheck, SelfInitiatedCheck
from nous.heartbeat.registry import CheckRegistry
from nous.runtime_config import RuntimeConfig
from nous.storage.models import AutonomySetting, AutonomySettingLog
from nous.undo_journal import UndoJournal
from tests.test_autonomy_store import _BrokenDatabase, _RaisesAtCommit
from tests.test_settings_store import _log, _rows

pytestmark = pytest.mark.postgres_only

OWNER_VALUE = "settings-1b-owner-value"
OWNER = {"X-Nous-Owner-Secret": OWNER_VALUE}
_KEYS = bindparam("keys", expanding=True)


@pytest.fixture
def agent_id() -> str:
    return f"test-settings-1b-{uuid.uuid4().hex[:12]}"


@pytest_asyncio.fixture
async def cleanup(db, agent_id: str):
    """This agent's rows, and the four keys' rows of ``nous_system.config`` (it has no agent) as they were."""
    async with db.session() as session:
        before = await _config(db)
        await session.execute(text("DELETE FROM nous_system.config WHERE key IN :keys").bindparams(_KEYS), _ALL)
        await session.commit()
    yield
    async with db.session() as session:
        for model in (AutonomySetting, AutonomySettingLog):
            await session.execute(delete(model).where(model.agent_id == agent_id))
        await session.execute(text("DELETE FROM nous_system.config WHERE key IN :keys").bindparams(_KEYS), _ALL)
        await session.commit()
    for key, value in before.items():
        await _put_config(db, key, value)


@pytest.fixture
def runtime(monkeypatch) -> RuntimeConfig:
    """A RuntimeConfig of this test's own (the one before it is put back)."""
    monkeypatch.setattr(RuntimeConfig, "_instance", None)
    return RuntimeConfig.get()


_ALL = {"keys": list(RUNTIME_CONFIG_KEYS)}


async def _config(db) -> dict[str, Any]:
    async with db.session() as session:
        query = text("SELECT key, value FROM nous_system.config WHERE key IN :keys").bindparams(_KEYS)
        return dict((await session.execute(query, _ALL)).all())


async def _put_config(db, key: str, value: Any) -> None:
    """A row as an older image writes it (RuntimeConfig.persist_to_db)."""
    async with db.session() as session:
        await RuntimeConfig().persist_to_db(session, key, value)


def _args(agent_id: str, **over) -> dict:
    return {
        "_env_file": None,
        "agent_id": agent_id,
        "autonomy_settings_enabled": True,
        "owner_route_secret_sha256": hashlib.sha256(OWNER_VALUE.encode()).hexdigest(),
        **over,
    }


async def _store(db, agent_id: str, *, database: Any = None, load: bool = True, **over) -> tuple[Settings, Any]:
    args = _args(agent_id, **over)
    settings = Settings(**args)
    store = AutonomyStore(database or db, settings, make_candidate=lambda o: Settings(**{**args, **o}))
    if load:
        await store.load()
    return settings, store


def _checks(settings: Settings) -> CheckRegistry:
    registry = CheckRegistry()
    registry.register(HealthCheck(SimpleNamespace(), SimpleNamespace(), settings), permanent=True)
    registry.register(SelfInitiatedCheck(SimpleNamespace(), SimpleNamespace(), settings), permanent=True)
    return registry


def _app(db, settings: Settings, store: Any, registry: CheckRegistry | None = None) -> Any:
    ns = SimpleNamespace
    runner = ns(registry=registry or _checks(settings), finding_store=None)
    return create_app(ns(), ns(), ns(schedules=None), ns(), db, settings, heartbeat_runner=runner, autonomy=store)


async def _send(app, method: str, path: str, **kwargs) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nous") as client:
        return await client.request(method, path, **kwargs)


# ---- the store: on_apply ------------------------------------------------------------------------------------------


async def test_a_hook_sees_each_set_in_place_and_one_that_fails_stops_nothing(db, agent_id, cleanup, caplog):
    # mutants: _set calls no hook / a hook's error escapes the save
    settings, store = await _store(db, agent_id)
    seen: list[tuple] = []

    def broken(*_args: Any) -> None:
        raise RuntimeError("the component is gone")

    store.on_apply("heartbeat_health_interval", broken)
    store.on_apply("heartbeat_health_interval", lambda s, old, new: seen.append((s is settings, old, new)))
    assert await store.set_setting("heartbeat_health_interval", 900, "owner") is True
    assert settings.heartbeat_health_interval == 900 and seen == [(True, 3600, 900)]
    assert any("RuntimeError" in r.getMessage() for r in caplog.records if r.name == store_module.__name__)

    # A later load applies the saved value through the hook too (the not-loaded retry, a restart).
    later, again = await _store(db, agent_id, load=False)
    loaded: list[tuple] = []
    again.on_apply("heartbeat_health_interval", lambda s, old, new: loaded.append((old, new)))
    await again.load()
    assert loaded == [(3600, 900)] and later.heartbeat_health_interval == 900

    assert await store.clear_setting("heartbeat_health_interval", "owner") is True
    assert settings.heartbeat_health_interval == 3600 and seen[-1] == (True, 900, 3600)


def test_a_hook_is_only_for_a_setting():
    store = AutonomyStore(None, Settings(_env_file=None, agent_id="hooks"))
    with pytest.raises(AssertionError):
        store.on_apply("max_turns", lambda *a: None)  # a limit: the store has no hook for it


async def test_the_check_interval_hook_moves_the_running_check(db, agent_id, cleanup):
    # mutant: _hook_check_intervals registers nothing / pushes to the wrong check
    settings, store = await _store(db, agent_id)
    registry = _checks(settings)
    main._hook_check_intervals(store, registry)
    await store.set_setting("heartbeat_health_interval", 900, "owner")
    await store.set_setting("heartbeat_self_initiated_interval", 600, "owner")
    assert (registry.get_check("health").interval, registry.get_check("self_initiated").interval) == (900, 600)
    await store.clear_setting("heartbeat_health_interval", "owner")
    assert registry.get_check("health").interval == 3600


# ---- the store: nous_system.config ------------------------------------------------------------------------------


async def test_the_runtime_config_keys_are_also_written_to_nous_system_config(db, agent_id, cleanup):
    # mutants: no dual-write / a reset leaves the row / undo misses it / another key written there
    settings, store = await _store(db, agent_id)
    await store.set_setting("vector_weight", 0.4, "owner")
    await store.set_setting("rrf_k", 25, "owner")
    await store.set_setting("mmr_enabled", True, "owner")
    assert await _config(db) == {"vector_weight": 0.4, "rrf_k": 25}
    async with db.session() as session:
        assert (
            await session.execute(text("SELECT count(*) FROM nous_system.config WHERE key = 'mmr_enabled'"))
        ).scalar_one() == 0
    await store.clear_setting("vector_weight", "owner")
    assert await _config(db) == {"rrf_k": 25} and settings.vector_weight == 0.7
    reset = (await store.last_changes(["vector_weight"]))["vector_weight"]
    assert await store.undo(reset.id, "owner") is True
    assert await _config(db) == {"vector_weight": 0.4, "rrf_k": 25} and settings.vector_weight == 0.4


async def test_a_value_in_nous_system_config_is_copied_with_its_record(db, agent_id, cleanup, caplog):
    # mutants: no copy / the copy writes no record (so the load skips it) / a bad value copied
    caplog.set_level(logging.INFO)
    await _put_config(db, "vector_weight", 0.5)
    await _put_config(db, "rrf_k", 30)
    await _put_config(db, "temporal_said_date_enabled", True)
    await _put_config(db, "cross_encoder_enabled", "yes")  # not a bool: never copied
    settings, store = await _store(db, agent_id)
    assert await _rows(db, agent_id) == {"vector_weight": 0.5, "rrf_k": 30, "temporal_said_date_enabled": True}
    assert sorted(await _log(db, agent_id)) == [
        ("rrf_k", None, 30),
        ("temporal_said_date_enabled", None, True),
        ("vector_weight", None, 0.5),
    ]
    async with db.session() as session:
        actors = (
            await session.execute(
                text("SELECT DISTINCT actor FROM nous_system.autonomy_settings_log WHERE agent_id = :a"),
                {"a": agent_id},
            )
        ).scalars()
        assert set(actors) == {COPIED}
    assert (settings.vector_weight, settings.rrf_k, settings.temporal_said_date_enabled) == (0.5, 30, True)
    assert settings.cross_encoder_enabled is False and store.setting_source("vector_weight") == "here"
    said = [r.getMessage() for r in caplog.records if r.name == store_module.__name__]
    assert any("cross_encoder_enabled" in line and "not one this version takes" in line for line in said)


async def test_a_reset_is_never_copied_back(db, agent_id, cleanup):
    # mutant: the copy brings back a key the owner reset (its config row would have to survive the reset)
    await _put_config(db, "vector_weight", 0.5)
    settings, store = await _store(db, agent_id)
    assert settings.vector_weight == 0.5
    await store.clear_setting("vector_weight", "owner")  # the owner's reset also deletes the config row
    assert await _config(db) == {}
    later, again = await _store(db, agent_id)
    assert later.vector_weight == 0.7 and await _rows(db, agent_id) == {}
    assert again.setting_source("vector_weight") == "default"


async def test_a_value_an_older_image_changed_is_copied_on_the_way_back(db, agent_id, cleanup):
    # mutants: the copy skips a key with a saved row or a record / it copies again a value already saved
    await _put_config(db, "vector_weight", 0.5)
    await _store(db, agent_id)
    await _put_config(db, "vector_weight", 0.6)  # a rollback: the older image's POST /admin/search-weights
    later, _again = await _store(db, agent_id)
    assert later.vector_weight == 0.6 and await _rows(db, agent_id) == {"vector_weight": 0.6}
    assert sorted(await _log(db, agent_id)) == [("vector_weight", None, 0.5), ("vector_weight", None, 0.6)]
    await _store(db, agent_id)  # the same value again: no new record
    assert len(await _log(db, agent_id)) == 2


async def test_a_saved_row_with_no_record_is_replaced_by_the_copy(db, agent_id, cleanup):
    # mutant: the copy inserts without its on-conflict update, so the row written past the store stays (unapplied)
    async with db.session() as session:
        session.add(AutonomySetting(agent_id=agent_id, key="rrf_k", value=45, updated_by="owner"))  # no record
        await session.commit()
    await _put_config(db, "rrf_k", 30)
    settings, store = await _store(db, agent_id)
    assert settings.rrf_k == 30 and await _rows(db, agent_id) == {"rrf_k": 30}
    assert store.setting_source("rrf_k") == "here"


async def test_nothing_is_copied_while_the_saved_settings_are_ignored(db, agent_id, cleanup):
    # mutant: the copy runs with the kill switch on
    await _put_config(db, "rrf_k", 30)
    ignored, _store_ = await _store(db, agent_id, settings_overrides_ignored=True)
    assert ignored.rrf_k == 60 and await _rows(db, agent_id) == {} and await _log(db, agent_id) == []
    settings, _again = await _store(db, agent_id)  # the switch off again: copied now
    assert settings.rrf_k == 30


async def test_with_the_kill_switch_the_overrides_hold(db, agent_id, cleanup, runtime):
    # mutant: the store owns the four keys while its saved settings are ignored, so the run falls to the env values
    await _put_config(db, "vector_weight", 0.5)
    async with db.session() as session:
        await runtime.load_from_db(session)
    settings = Settings(**_args(agent_id, settings_overrides_ignored=True))
    store = await main._load_autonomy(settings, db)
    try:
        assert store.loaded is True and runtime.store_owns is False
        assert runtime.get_vector_weight(settings) == 0.5 and settings.vector_weight == 0.7
        assert await _rows(db, agent_id) == {}
        answer = (await _send(_app(db, settings, store), "GET", "/admin/search-weights")).json()
        assert (answer["vector_weight"], answer["source"]) == (0.5, "runtime_override")  # the route says the same
    finally:
        await store.close()


async def test_a_copy_that_fails_fails_the_read_and_is_tried_again(db, agent_id, cleanup, monkeypatch, runtime):
    # mutants: the copy's failure is swallowed, so this run keeps the server's values until a restart / the background
    # read skips the copy
    await _put_config(db, "rrf_k", 30)
    real, calls = store_module.setting_problem, []

    def broken_once(*args: Any) -> Any:
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("broken check")
        return real(*args)

    monkeypatch.setattr(store_module, "setting_problem", broken_once)
    # Hold the retry until the initial database read has finished, even on a busy host.
    retry = asyncio.Event()
    monkeypatch.setattr(store_module, "_sleep", lambda _: retry.wait())
    async with db.session() as session:
        await runtime.load_from_db(session)
    settings, store = await _store(db, agent_id, load=False)
    runtime.store = store
    await store.load()
    try:
        assert store.loaded is False and settings.rrf_k == 60 and await _rows(db, agent_id) == {}
        assert runtime.get_rrf_k(settings) == 30  # not loaded: the value RuntimeConfig read still holds
        retry.set()
        await asyncio.wait_for(store._retry, timeout=5)
        assert store.loaded is True and settings.rrf_k == 30 and await _rows(db, agent_id) == {"rrf_k": 30}
        assert runtime.store_owns is True and runtime.get_rrf_k(settings) == 30
    finally:
        await store.close()


async def test_a_store_lost_after_its_read_keeps_the_owners_values_not_the_start_overrides(
    db, agent_id, cleanup, runtime, monkeypatch
):
    # Codex P2. mutant: ownership follows ``loaded``, so when a later commit and its read-back fail the overrides read
    # at start come back: the owner's 0.4 turns into 0.5 again, and a reset rrf_k into 30
    monkeypatch.setattr(store_module, "RETRY_FIRST_SECONDS", 3600.0)
    await _put_config(db, "vector_weight", 0.5)
    await _put_config(db, "rrf_k", 30)
    async with db.session() as session:
        await runtime.load_from_db(session)
    settings, store = await _store(db, agent_id, load=False)
    runtime.store = store
    await store.load()
    try:
        assert (runtime.get_vector_weight(settings), runtime.get_rrf_k(settings)) == (0.5, 30)
        await store.set_setting("vector_weight", 0.4, "owner")
        await store.clear_setting("rrf_k", "owner")
        store._db = _RaisesAtCommit(db, landed=False, reads=False)
        with pytest.raises(ConnectionError):
            await store.set_setting("mmr_enabled", True, "owner")
        assert store.loaded is False and runtime.store_owns is True
        assert runtime.get_vector_weight(settings) == 0.4  # the owner's value, not the 0.5 read at start
        assert runtime.get_rrf_k(settings) == 60  # the reset stays a reset: not the 30 read at start
    finally:
        await store.close()


async def test_the_copy_reads_only_this_agents_row(db, agent_id, cleanup):
    # mutant: the copy's saved-row query has no agent filter, so another agent's equal row stops this agent's copy
    other = f"{agent_id}-other"
    async with db.session() as session:
        session.add(AutonomySetting(agent_id=other, key="rrf_k", value=30, updated_by="owner"))
        await session.commit()
    try:
        await _put_config(db, "rrf_k", 30)
        settings, _store_ = await _store(db, agent_id)
        assert settings.rrf_k == 30 and await _rows(db, agent_id) == {"rrf_k": 30}
    finally:
        async with db.session() as session:
            await session.execute(delete(AutonomySetting).where(AutonomySetting.agent_id == other))
            await session.commit()


# ---- RuntimeConfig -----------------------------------------------------------------------------------------------

GETTERS = {
    "vector_weight": ("set_vector_weight", "get_vector_weight", "get_vector_weight_source", 0.2),
    "rrf_k": ("set_rrf_k", "get_rrf_k", "get_rrf_k_source", 7),
    "cross_encoder_enabled": (
        "set_cross_encoder_enabled",
        "get_cross_encoder_enabled",
        "get_cross_encoder_enabled_source",
        True,
    ),
    "temporal_said_date_enabled": ("set_said_date_enabled", "get_said_date_enabled", None, True),
}


@pytest.mark.parametrize("key", list(GETTERS))
def test_with_the_store_on_the_getters_read_settings_not_the_overrides(key, runtime):
    # mutant: a getter (or its source) still reads _overrides while the store owns the key
    setter, getter, source, value = GETTERS[key]
    settings = Settings(_env_file=None)
    getattr(runtime, setter)(value)
    assert getattr(runtime, getter)(settings) == value  # no store (the evals): the override wins, as before
    if source:
        assert getattr(runtime, source)(settings) == "runtime_override"
    runtime.store = SimpleNamespace(settings_apply=False)  # not loaded yet, or the kill switch: the override holds
    assert getattr(runtime, getter)(settings) == value
    runtime.store = SimpleNamespace(settings_apply=True)
    assert getattr(runtime, getter)(settings) == getattr(settings, key)
    if source:
        assert getattr(runtime, source)(settings) == "default"


async def test_the_store_load_marks_the_keys_owned_and_shutdown_clears_it(runtime, monkeypatch):
    # mutant: _load_autonomy does not hand RuntimeConfig the store / shutdown leaves it
    class _Store:
        settings_apply = True

        def __init__(self, database: Any, settings: Any) -> None:
            pass

        async def load(self) -> None:
            return None

    monkeypatch.setattr(store_module, "AutonomyStore", _Store)
    assert await main._load_autonomy(Settings(_env_file=None), None) is None
    assert runtime.store_owns is False
    await main._load_autonomy(Settings(_env_file=None, autonomy_settings_enabled=True), None)
    assert runtime.store_owns is True
    await main.shutdown_components({})
    assert runtime.store_owns is False


# ---- the routes --------------------------------------------------------------------------------------------------


async def test_search_weights_are_saved_through_the_store(db, agent_id, cleanup, runtime):
    # mutants: the route still sets the override / writes one value before checking the other / source from overrides
    settings, store = await _store(db, agent_id)
    runtime.store = store
    app = _app(db, settings, store)
    ok = await _send(app, "POST", "/admin/search-weights", headers=OWNER, json={"vector_weight": 0.4, "rrf_k": 25})
    assert ok.status_code == 200
    assert ok.json() == {"vector_weight": 0.4, "keyword_weight": 0.6, "rrf_k": 25, "source": "runtime_override"}
    assert await _rows(db, agent_id) == {"vector_weight": 0.4, "rrf_k": 25}
    assert await _config(db) == {"vector_weight": 0.4, "rrf_k": 25}
    assert runtime._overrides == {}
    bad = await _send(app, "POST", "/admin/search-weights", headers=OWNER, json={"vector_weight": 0.3, "rrf_k": 0})
    assert bad.status_code == 400 and bad.json() == {"error": "rrf_k must be >= 1"}
    assert settings.vector_weight == 0.4  # checked first, so nothing was saved
    # The setting's own range is checked before either is saved too (the route's own check stops at >= 1).
    above = await _send(app, "POST", "/admin/search-weights", headers=OWNER, json={"vector_weight": 0.3, "rrf_k": 5000})
    assert above.status_code == 400 and "saved" not in above.json()
    assert (settings.vector_weight, settings.rrf_k) == (0.4, 25)
    assert (await _send(app, "GET", "/admin/search-weights")).json()["source"] == "runtime_override"
    await store.clear_setting("vector_weight", "owner")
    assert (await _send(app, "GET", "/admin/search-weights")).json()["source"] == "default"
    listed = await _send(app, "POST", "/admin/search-weights", headers=OWNER, json=[0.3])
    assert (listed.status_code, listed.json()) == (400, {"error": "Invalid JSON body"})


async def test_search_weights_name_a_server_value_env_var(db, agent_id, cleanup, runtime):
    # mutant: the store's "server" source is not put in the route's own words
    settings, store = await _store(db, agent_id, vector_weight=0.6)
    runtime.store = store
    answer = (await _send(_app(db, settings, store), "GET", "/admin/search-weights")).json()
    assert (answer["vector_weight"], answer["source"]) == (0.6, "env_var")


async def test_a_save_that_fails_names_the_field_and_what_was_saved_before(db, agent_id, cleanup, monkeypatch):
    # mutants: the failure escapes as an unhandled error / the fields saved before it are not named
    settings, store = await _store(db, agent_id)
    app = _app(db, settings, store)
    real = store.set_setting

    async def second_fails(key: str, value: Any, actor: str, **kwargs: Any) -> bool:
        if key == "heartbeat_quiet_end":
            raise RuntimeError("connection lost")
        return await real(key, value, actor, **kwargs)

    monkeypatch.setattr(store, "set_setting", second_fails)
    failed = await _send(app, "PUT", "/heartbeat/config", headers=OWNER, json={"quiet_start": 22, "quiet_end": 7})
    assert failed.status_code == 500
    assert failed.json() == {"error": "heartbeat_quiet_end could not be saved.", "saved": ["heartbeat_quiet_start"]}
    assert "connection lost" not in failed.text


async def test_with_the_kill_switch_on_the_admin_routes_save_nothing(db, agent_id, cleanup):
    # mutant: the route falls back to the override while the store refuses
    settings, store = await _store(db, agent_id, settings_overrides_ignored=True)
    app = _app(db, settings, store)
    for path, body in (("/admin/search-weights", {"rrf_k": 25}), ("/admin/said-date", {"enabled": True})):
        response = await _send(app, "POST", path, headers=OWNER, json=body)
        assert response.status_code == 503 and response.json()["error"] == IGNORED_TEXT, path
    heartbeat = await _send(app, "PUT", "/heartbeat/config", headers=OWNER, json={"tick_interval": 45})
    assert heartbeat.status_code == 503 and heartbeat.json() == {"error": IGNORED_TEXT, "saved": []}
    assert (settings.rrf_k, settings.temporal_said_date_enabled, settings.heartbeat_tick_interval) == (60, False, 30)
    assert await _rows(db, agent_id) == {} and await _config(db) == {}


async def test_said_date_is_saved_through_the_store_and_answers_persisted(db, agent_id, cleanup, runtime):
    # mutants: the route sets the override / persisted stays True when the commit failed
    settings, store = await _store(db, agent_id)
    runtime.store = store
    app = _app(db, settings, store)
    ok = await _send(app, "POST", "/admin/said-date", headers=OWNER, json={"enabled": True})
    assert ok.json() == {"enabled": True, "persisted": True, "render_enabled": False, "settings_page": True}
    assert await _rows(db, agent_id) == {"temporal_said_date_enabled": True} and runtime._overrides == {}
    assert await _config(db) == {"temporal_said_date_enabled": True}

    store._db = _RaisesAtCommit(db, landed=False)
    lost = await _send(app, "POST", "/admin/said-date", headers=OWNER, json={"enabled": False})
    assert lost.status_code == 200
    assert lost.json() == {"enabled": True, "persisted": False, "render_enabled": False, "settings_page": True}
    assert await _config(db) == {"temporal_said_date_enabled": True}  # the dual-write was in the lost transaction


async def test_heartbeat_config_is_checked_whole_then_saved_field_by_field(db, agent_id, cleanup, monkeypatch):
    # mutants: no journal skip / no range check / a field saved before another one is refused / no hook to the check
    settings, store = await _store(db, agent_id)
    registry = _checks(settings)
    main._hook_check_intervals(store, registry)
    app = _app(db, settings, store, registry)

    async def no_snapshot(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("an undo-journal snapshot was taken")

    monkeypatch.setattr(undo_journal, "record_safe", no_snapshot)
    for body, error in (
        ({"tick_interval": 45, "quiet_start": 24}, "Quiet hours start must be from 0 to 23 (hour (UTC))."),
        ({"tick_interval": 0}, "Time between heartbeat rounds must be from 5 to 3600 (seconds)."),
        ({"tick_interval": True}, "Time between heartbeat rounds must be a whole number."),
    ):
        refused = await _send(app, "PUT", "/heartbeat/config", headers=OWNER, json=body)
        assert (refused.status_code, refused.json()) == (400, {"error": error})
    assert settings.heartbeat_tick_interval == 30 and await _rows(db, agent_id) == {}

    ok = await _send(app, "PUT", "/heartbeat/config", headers=OWNER, json={"tick_interval": 45, "health_interval": 900})
    assert ok.json() == {"status": "updated", "fields": ["tick_interval", "health_interval"]}
    assert (settings.heartbeat_tick_interval, registry.get_check("health").interval) == (45, 900)
    assert await _rows(db, agent_id) == {"heartbeat_tick_interval": 45, "heartbeat_health_interval": 900}
    assert await _config(db) == {}  # not a RuntimeConfig key

    real = store.set_setting

    async def second_refused(key: str, value: Any, actor: str, **kwargs: Any) -> bool:
        if key == "heartbeat_quiet_end":
            raise AutonomyRefused(409, "changed a moment ago")
        return await real(key, value, actor, **kwargs)

    monkeypatch.setattr(store, "set_setting", second_refused)
    partial = await _send(app, "PUT", "/heartbeat/config", headers=OWNER, json={"quiet_start": 22, "quiet_end": 7})
    assert partial.status_code == 409
    assert partial.json() == {"error": "changed a moment ago", "saved": ["heartbeat_quiet_start"]}
    assert (settings.heartbeat_quiet_start, settings.heartbeat_quiet_end) == (22, 8)


async def test_heartbeat_config_while_the_store_is_not_loaded_changes_nothing(db, agent_id, cleanup, monkeypatch):
    # mutant: the route falls back to the in-memory set while the store cannot save
    monkeypatch.setattr(store_module, "RETRY_FIRST_SECONDS", 3600.0)
    settings, store = await _store(db, agent_id, database=_BrokenDatabase())
    try:
        assert store.loaded is False
        app = _app(db, settings, store)
        response = await _send(app, "PUT", "/heartbeat/config", headers=OWNER, json={"tick_interval": 45})
        assert (response.status_code, response.json()) == (503, {"error": NOT_LOADED_WRITE, "saved": []})
        assert settings.heartbeat_tick_interval == 30
    finally:
        await store.close()


async def test_heartbeat_config_with_the_store_off_is_in_memory_as_before(db, agent_id, cleanup):
    # mutants: the store branch is taken while the flag is off (a store object is still passed) / the interval is not
    # pushed to the running check
    settings, store = await _store(db, agent_id, load=False, autonomy_settings_enabled=False)
    registry = _checks(settings)
    app = _app(db, settings, store, registry)
    body = {"tick_interval": 45, "health_interval": 900, "bogus": 1}
    response = await _send(app, "PUT", "/heartbeat/config", headers=OWNER, json=body)
    assert response.json() == {"status": "updated", "fields": ["tick_interval", "health_interval"]}
    assert (settings.heartbeat_tick_interval, registry.get_check("health").interval) == (45, 900)
    assert await _rows(db, agent_id) == {}


async def test_a_heartbeat_snapshot_is_not_restored_past_the_store(db, agent_id, cleanup, tmp_path):
    # mutant: the restore applies the snapshot in place (unsaved, unrecorded) while the store is on
    settings, store = await _store(db, agent_id, workspace_dir=str(tmp_path))
    journal = UndoJournal(str(tmp_path / ".nous-undo"))
    undo_journal.set_journal(journal)
    try:
        sid = await journal.record("config", "heartbeat_config", "heartbeat_config", {"tick_interval": 99})
        app = _app(db, settings, store)
        response = await _send(app, "POST", f"/undo/snapshots/{sid}/restore", headers=OWNER)
        assert response.status_code == 409
        assert response.json() == {"success": False, "message": CONFIG_ON_SETTINGS, "pre_restore_id": None}
        assert settings.heartbeat_tick_interval == 30 and len(await journal.list(10)) == 1  # no pre-restore snapshot

        # mutant: the restore is refused with the store off too
        off, off_store = await _store(db, agent_id, load=False, autonomy_settings_enabled=False)
        restored = await _send(_app(db, off, off_store), "POST", f"/undo/snapshots/{sid}/restore", headers=OWNER)
        assert restored.status_code == 200 and off.heartbeat_tick_interval == 99
    finally:
        undo_journal.set_journal(None)


# ---- through the real create_components --------------------------------------------------------------------------


def test_at_start_the_copy_applies_and_a_saved_interval_reaches_the_running_check(db, monkeypatch):
    # mutants: create_components hooks no check interval / _load_autonomy leaves the overrides read
    from tests.test_autonomy_boot import _run, _sql

    agent_id = f"test-settings-1b-boot-{uuid.uuid4().hex[:8]}"
    settings = Settings(
        **_args(agent_id),
        ANTHROPIC_API_KEY="test-key",
        heartbeat_enabled=True,
        subtask_enabled=False,
        schedule_enabled=False,
        dag_enabled=False,
        mcp_enabled=False,
    )
    monkeypatch.setattr(RuntimeConfig, "_instance", None)

    async def already_migrated(engine: Any) -> None:
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO nous_system.agents (id, name, config) VALUES (:id, 'x', '{}')"), {"id": agent_id}
            )

    monkeypatch.setattr(main, "run_migrations", already_migrated)
    clear = ("DELETE FROM nous_system.config WHERE key IN ('vector_weight', 'rrf_k')", {})

    async def scenario() -> None:
        await _sql(
            settings, clear, ("INSERT INTO nous_system.config (key, value) VALUES ('vector_weight', '0.55')", {})
        )
        components: dict | None = None
        try:
            components = await main.create_components(settings)
            store, runtime = components["autonomy"], RuntimeConfig.get()
            assert runtime.store_owns is True and runtime._overrides.get("vector_weight") == 0.55
            assert settings.vector_weight == 0.55 and store.setting_source("vector_weight") == "here"
            await store.set_setting("heartbeat_health_interval", 900, "owner")
            assert components["heartbeat_runner"].registry.get_check("health").interval == 900
            await store.clear_setting("vector_weight", "owner")
            assert runtime.get_vector_weight(settings) == 0.7  # the override loaded from the config row is not read
        finally:
            if components is not None:
                await main.shutdown_components(components)
            assert RuntimeConfig.get().store_owns is False
            await _sql(
                settings,
                clear,
                ("DELETE FROM nous_system.autonomy_settings WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.autonomy_settings_log WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM heart.rubric_versions WHERE agent_id = :a", {"a": agent_id}),
                ("DELETE FROM nous_system.agents WHERE id = :a", {"a": agent_id}),
            )

    _run(scenario)
