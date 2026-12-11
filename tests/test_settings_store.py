"""Settings to UI, Phase 1a: the store's ``SETTINGS`` branches (real Postgres). A change is checked for its JSON type
and range, validated by a candidate ``Settings`` keyed by environment name, written with its record in one transaction
and set in place; at start a row is applied only when its newest record holds the same value. Each test names the mutant
it kills. Only names and plain values are asserted: no Settings object or dump is ever compared or printed."""

from __future__ import annotations

import asyncio
import logging
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from nous.autonomy import registry
from nous.autonomy import store as store_module
from nous.autonomy.registry import Setting
from nous.autonomy.store import IGNORED_TEXT, AutonomyRefused, AutonomyStore
from nous.config import Settings
from nous.storage.models import AutonomySetting, AutonomySettingLog, ToolGuardRow
from tests.test_autonomy_store import _RaisesAtCommit

pytestmark = pytest.mark.postgres_only

SECRET = "sk-test-SECRET-do-not-echo-4242"


@pytest.fixture
def agent_id() -> str:
    return f"test-settings-{uuid.uuid4().hex[:12]}"


@pytest_asyncio.fixture
async def cleanup(db, agent_id: str):
    yield
    async with db.session() as session:
        for model in (AutonomySetting, AutonomySettingLog, ToolGuardRow):
            await session.execute(delete(model).where(model.agent_id == agent_id))
        await session.commit()


def _args(agent_id: str, **over) -> dict:
    return {"_env_file": None, "agent_id": agent_id, "autonomy_settings_enabled": True, **over}


async def _store(db, agent_id: str, **over) -> tuple[Settings, AutonomyStore]:
    """A loaded store over a fresh Settings; its candidates are built from the same arguments, as prod builds both
    from the same environment."""
    args = _args(agent_id, **over)
    settings = Settings(**args)
    store = AutonomyStore(db, settings, make_candidate=lambda overrides: Settings(**{**args, **overrides}))
    await store.load()
    return settings, store


async def _rows(db, agent_id: str) -> dict:
    async with db.session() as session:
        rows = (await session.execute(select(AutonomySetting).where(AutonomySetting.agent_id == agent_id))).scalars()
        return {row.key: row.value for row in rows}


async def _log(db, agent_id: str) -> list[tuple]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(AutonomySettingLog)
                .where(AutonomySettingLog.agent_id == agent_id)
                .order_by(AutonomySettingLog.id)
            )
        ).scalars()
        return [(row.key, row.old_value, row.new_value) for row in rows]


async def _insert(db, agent_id: str, key: str, value, *, logged=None) -> None:
    """A row written past the store, with a record of ``logged`` when it is given."""
    async with db.session() as session:
        session.add(AutonomySetting(agent_id=agent_id, key=key, value=value, updated_by="owner"))
        if logged is not None:
            session.add(AutonomySettingLog(agent_id=agent_id, key=key, old_value=None, new_value=logged, actor="owner"))
        await session.commit()


def _other_value(setting: Setting, now):
    """A valid value of ``setting`` that differs from ``now``."""
    if isinstance(now, bool):
        return not now
    value = setting.high if now != setting.high else setting.low
    return int(value) if isinstance(now, int) else float(value)


# ---- writing -----------------------------------------------------------------------------------------------------


async def test_a_set_is_written_with_its_record_applied_and_a_repeat_writes_nothing(db, agent_id, cleanup):
    # mutant: the apply after commit dropped / the no-op check dropped
    settings, store = await _store(db, agent_id)
    assert store.setting_source("relevance_drop_ratio") == "default"
    assert await store.set_setting("relevance_drop_ratio", 0.8, "owner") is True
    assert settings.relevance_drop_ratio == 0.8
    assert store.setting_source("relevance_drop_ratio") == "here"
    assert await _rows(db, agent_id) == {"relevance_drop_ratio": 0.8}
    assert await store.set_setting("relevance_drop_ratio", 0.8, "owner") is False
    assert await _log(db, agent_id) == [("relevance_drop_ratio", None, 0.8)]


async def test_a_whole_number_for_a_float_field_is_stored_as_validated(db, agent_id, cleanup):
    settings, store = await _store(db, agent_id)
    await store.set_setting("relevance_drop_ratio", 1, "owner")
    assert type(settings.relevance_drop_ratio) is float and settings.relevance_drop_ratio == 1.0
    assert await store.set_setting("relevance_drop_ratio", 1.0, "owner") is False  # the no-op check and GET agree


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("relevance_drop_ratio", True),  # a bool is not a number
        ("relevance_drop_ratio", "0.5"),  # text is not a number
        ("relevance_drop_ratio", float("nan")),
        ("relevance_drop_ratio", 1.5),  # above high
        ("mmr_enabled", "yes"),  # "yes" is not a bool
        ("mmr_enabled", 1),  # a number is not a bool
        ("mmr_enabled", None),
        ("cross_encoder_max_candidates", 2.0),  # not a whole number
        ("cross_encoder_max_candidates", 0),  # below low
        ("session_idle_timeout", [60]),
    ],
)
async def test_a_wrong_type_or_range_is_400_and_writes_nothing(db, agent_id, cleanup, key, value):
    # mutant: the strict JSON type check or the range check dropped
    settings, store = await _store(db, agent_id)
    before = getattr(settings, key)
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_setting(key, value, "owner")
    assert refused.value.status == 400
    assert registry.setting_by_key(key).label in str(refused.value)
    assert getattr(settings, key) == before
    assert await _rows(db, agent_id) == {} and await _log(db, agent_id) == []


async def test_a_value_the_candidate_refuses_is_400_with_no_secret_and_nothing_written(
    db, agent_id, cleanup, monkeypatch
):
    # mutant: the candidate not built, or its error passed on with its input or context
    monkeypatch.setattr(registry, "SETTINGS", (Setting("fact_format_max_chars", "Fact cap", "characters", 0, 1000),))
    settings, store = await _store(db, agent_id, ANTHROPIC_API_KEY=SECRET, DB_PASSWORD=SECRET)
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_setting("fact_format_max_chars", 10, "owner")  # inside the row's range, below the field's ge=50
    text = str(refused.value)
    assert refused.value.status == 400 and text.startswith("Fact cap:")
    assert SECRET not in text and "fact_format_max_chars" not in text and "10" not in text
    assert settings.fact_format_max_chars == 200
    assert await _rows(db, agent_id) == {} and await _log(db, agent_id) == []


async def test_an_aliased_key_is_set_by_its_environment_name(db, agent_id, cleanup):
    # mutant: the candidate keyed by field name (extra="ignore" drops it and the old value "validates")
    settings, store = await _store(db, agent_id)
    await store.set_setting("session_idle_timeout", 120, "owner")
    assert settings.session_idle_timeout == 120
    assert await _rows(db, agent_id) == {"session_idle_timeout": 120}


async def test_a_name_keyed_candidate_is_caught(db, agent_id, cleanup, monkeypatch):
    # mutant: the "candidate holds the requested value" check dropped
    monkeypatch.setattr(store_module, "_init_name", lambda key: key)
    settings, store = await _store(db, agent_id)
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_setting("session_idle_timeout", 120, "owner")
    assert refused.value.status == 400
    assert settings.session_idle_timeout == 1800 and await _rows(db, agent_id) == {}


@pytest.mark.parametrize("setting", registry.SETTINGS, ids=lambda s: s.key)
def test_the_candidate_holds_a_new_value_of_every_registered_key(setting):
    # mutant: a field or before-validator that changes the value (the validator-write scan would miss it)
    args = _args("test-settings-candidate")
    store = AutonomyStore(None, Settings(**args), make_candidate=lambda overrides: Settings(**{**args, **overrides}))
    value = _other_value(setting, store.setting_host[setting.key])
    assert store_module.setting_problem(setting, value) is None
    assert getattr(store._candidate({setting.key: value}), setting.key) == value


@pytest.mark.parametrize("setting", registry.SETTINGS, ids=lambda s: s.key)
async def test_every_registered_key_is_saved_and_reset_through_the_store(db, agent_id, cleanup, setting):
    # mutant: a key the write path cannot hold (an alias, a type or a validator the scan missed)
    settings, store = await _store(db, agent_id)
    server = store.setting_host[setting.key]
    value = _other_value(setting, server)
    assert await store.set_setting(setting.key, value, "owner") is True
    assert getattr(settings, setting.key) == value and store.setting_source(setting.key) == "here"
    assert await store.clear_setting(setting.key, "owner") is True
    assert getattr(settings, setting.key) == server and await _rows(db, agent_id) == {}


async def test_a_stale_expected_is_409_and_a_matching_one_lands(db, agent_id, cleanup):
    settings, store = await _store(db, agent_id)
    await store.set_setting("mmr_enabled", True, "owner", expected=None)
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_setting("mmr_enabled", False, "owner", expected=None)  # the page read before the change
    assert refused.value.status == 409 and settings.mmr_enabled is True
    newest = (await store.last_changes(["mmr_enabled"]))["mmr_enabled"].id
    assert await store.clear_setting("mmr_enabled", "owner", expected=newest) is True
    assert settings.mmr_enabled is False


async def test_a_reset_returns_to_the_servers_value(db, agent_id, cleanup):
    # mutant: a reset set the code default instead of the server's value
    settings, store = await _store(db, agent_id, relevance_drop_ratio=0.3)
    assert store.setting_source("relevance_drop_ratio") == "server"
    await store.set_setting("relevance_drop_ratio", 0.9, "owner")
    assert await store.clear_setting("relevance_drop_ratio", "owner") is True
    assert settings.relevance_drop_ratio == 0.3 and store.setting_source("relevance_drop_ratio") == "server"
    assert await store.clear_setting("relevance_drop_ratio", "owner") is False
    assert await _rows(db, agent_id) == {}
    assert await _log(db, agent_id) == [("relevance_drop_ratio", None, 0.9), ("relevance_drop_ratio", 0.9, None)]


async def test_two_changes_of_one_setting_at_once_are_serialised(db, agent_id, cleanup):
    # mutant: the store lock dropped (no row yet, so FOR UPDATE locks nothing and both would read "no value")
    settings, store = await _store(db, agent_id)
    await asyncio.gather(
        store.set_setting("cross_encoder_max_candidates", 40, "owner"),
        store.set_setting("cross_encoder_max_candidates", 50, "proxy"),
    )
    log = await _log(db, agent_id)
    assert len(log) == 2
    first, second = log
    assert first[1] is None and second[1] == first[2]
    assert (
        settings.cross_encoder_max_candidates
        == second[2]
        == (await _rows(db, agent_id))["cross_encoder_max_candidates"]
    )


async def test_undo_goes_through_the_settings_branch(db, agent_id, cleanup):
    # mutant: undo sends a setting to set_limit (404)
    settings, store = await _store(db, agent_id)
    await store.set_setting("mmr_enabled", True, "owner")
    await store.set_setting("staleness_half_life_days", 14, "owner")
    await store.set_setting("staleness_half_life_days", 60, "owner")
    changes = await store.changes(kind="settings")
    assert await store.undo(changes[0].id, "owner") is True  # 60 -> 14
    assert settings.staleness_half_life_days == 14
    first = next(c for c in changes if c.key == "mmr_enabled")
    assert await store.undo(first.id, "owner") is True  # True -> the server's value
    assert settings.mmr_enabled is False and "mmr_enabled" not in await _rows(db, agent_id)


async def test_the_limits_log_leaves_out_settings_and_the_settings_log_holds_only_them(db, agent_id, cleanup):
    # mutant: changes(kind="limits") not excluding SETTINGS keys
    _settings, store = await _store(db, agent_id)
    await store.set_setting("mmr_enabled", True, "owner")
    await store.set_limit("max_turns", 100, "owner")
    assert [c.key for c in await store.changes(kind="limits")] == ["max_turns"]
    assert [c.key for c in await store.changes(kind="settings")] == ["mmr_enabled"]
    assert {c.key for c in await store.changes(kind="all")} == {"max_turns", "mmr_enabled"}


# ---- loading -----------------------------------------------------------------------------------------------------


async def test_a_saved_setting_is_applied_at_the_next_start(db, agent_id, cleanup):
    _settings, store = await _store(db, agent_id)
    await store.set_setting("session_idle_timeout", 300, "owner")
    await store.set_setting("graph_inferred_edge_penalty", 0.5, "owner")
    settings, store = await _store(db, agent_id)
    assert (settings.session_idle_timeout, settings.graph_inferred_edge_penalty) == (300, 0.5)
    assert store.setting_source("session_idle_timeout") == "here"


async def test_a_row_without_a_matching_record_is_skipped_at_start(db, agent_id, cleanup, caplog):
    # mutant: the log-match check dropped (a row written straight into the table would be applied)
    caplog.set_level(logging.WARNING)
    await _insert(db, agent_id, "mmr_enabled", True)  # no record
    await _insert(db, agent_id, "fact_pin_top_k", 5, logged=3)  # the record holds another value
    await _insert(db, agent_id, "cross_encoder_max_candidates", 0, logged=0)  # matched, but below the range
    await _insert(db, agent_id, "staleness_half_life_days", 14, logged=14)  # good
    await _insert(db, agent_id, "max_turns", 100)  # an F115 limit with no record still loads
    settings, store = await _store(db, agent_id)
    assert settings.mmr_enabled is False and settings.fact_pin_top_k == 0
    assert settings.cross_encoder_max_candidates == 30
    assert settings.staleness_half_life_days == 14 and settings.max_turns == 100
    assert store.settings_owner == {"staleness_half_life_days": 14}
    warned = " ".join(r.getMessage() for r in caplog.records)
    assert "mmr_enabled has no matching change record" in warned
    assert "fact_pin_top_k has no matching change record" in warned
    assert "cross_encoder_max_candidates is not one this version takes" in warned


async def test_a_stored_value_the_candidate_refuses_is_skipped_and_the_rest_applied(
    db, agent_id, cleanup, monkeypatch, caplog
):
    # mutant: one bad row stops the load (no per-key fallback)
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(
        registry,
        "SETTINGS",
        (Setting("fact_format_max_chars", "Fact cap", "characters", 0, 1000), Setting("mmr_enabled", "Spread")),
    )
    await _insert(db, agent_id, "fact_format_max_chars", 10, logged=10)  # below the field's ge=50
    await _insert(db, agent_id, "mmr_enabled", True, logged=True)
    settings, store = await _store(db, agent_id)
    assert settings.fact_format_max_chars == 200 and settings.mmr_enabled is True
    assert "fact_format_max_chars does not validate" in " ".join(r.getMessage() for r in caplog.records)


async def test_the_kill_switch_ignores_saved_settings_refuses_a_save_and_allows_a_reset(db, agent_id, cleanup):
    # mutant: the kill switch not read at load
    _settings, store = await _store(db, agent_id)
    await store.set_setting("mmr_enabled", True, "owner")
    await store.set_limit("max_turns", 100, "owner")
    settings, store = await _store(db, agent_id, settings_overrides_ignored=True)
    assert settings.mmr_enabled is False and store.setting_source("mmr_enabled") == "default"
    assert settings.max_turns == 100  # F115 limits are not affected
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_setting("mmr_enabled", True, "owner")
    assert (refused.value.status, str(refused.value)) == (503, IGNORED_TEXT)
    assert await store.clear_setting("mmr_enabled", "owner") is True
    assert "mmr_enabled" not in await _rows(db, agent_id)


async def test_an_unreadable_store_keeps_each_setting_and_refuses_changes(db, agent_id, cleanup, caplog, monkeypatch):
    # mutant: the not-loaded path reverts settings to the server's values as it does limits
    monkeypatch.setattr(store_module, "RETRY_FIRST_SECONDS", 3600.0)  # no second read in this test
    settings, store = await _store(db, agent_id)
    await store.set_setting("mmr_enabled", True, "owner")
    await store.set_limit("max_turns", 100, "owner")
    store._db = _RaisesAtCommit(db, landed=True, reads=False)
    try:
        with pytest.raises(ConnectionError):
            await store.set_setting("fact_pin_top_k", 3, "owner")
        assert store.loaded is False
        assert settings.max_turns == 10  # a limit goes back to the host's value
        assert settings.mmr_enabled is True  # a setting keeps its last value
        with pytest.raises(AutonomyRefused) as refused:
            await store.set_setting("mmr_enabled", False, "owner")
        assert refused.value.status == 503
    finally:
        await store.close()


async def test_a_commit_that_lands_and_raises_applies_the_saved_setting(db, agent_id, cleanup):
    # mutant: _after_failed_commit has no settings branch (KeyError on the limits' baseline)
    settings, store = await _store(db, agent_id)
    store._db = _RaisesAtCommit(db, landed=True)
    with pytest.raises(ConnectionError):
        await store.set_setting("fact_pin_top_k", 3, "owner")
    assert store.loaded is True and settings.fact_pin_top_k == 3 and store.settings_owner == {"fact_pin_top_k": 3}
