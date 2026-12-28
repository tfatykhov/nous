"""F115: the store of the owner's autonomy settings (real Postgres): each change is written with its record in one
transaction and then applied in place; at start the stored values are checked again and applied in one pass."""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text

from nous.autonomy import store as store_module
from nous.autonomy import tool_guard
from nous.autonomy.registry import LIMITS
from nous.autonomy.store import (
    ASK_NOT_AVAILABLE,
    GUARD_NOT_AVAILABLE,
    NOT_LOADED_WRITE,
    SCOPE_NOT_AVAILABLE,
    SCOPE_UNKNOWN,
    SETTING_NOT_AVAILABLE,
    AutonomyRefused,
    AutonomyStore,
    tool_key,
)
from nous.config import Settings
from nous.storage.models import AutonomySetting, AutonomySettingLog, ToolGuardRow

pytestmark = pytest.mark.postgres_only


@pytest.fixture
def agent_id() -> str:
    return f"test-autonomy-{uuid.uuid4().hex[:12]}"


def _settings(agent_id: str, **over) -> Settings:
    values = {"autonomy_settings_enabled": True, "tool_guard_enabled": True, **over}
    return Settings(_env_file=None, agent_id=agent_id, **values)


@pytest_asyncio.fixture
async def cleanup(db, agent_id: str):
    yield
    async with db.session() as session:
        for model in (AutonomySetting, AutonomySettingLog, ToolGuardRow):
            await session.execute(delete(model).where(model.agent_id == agent_id))
        await session.commit()


async def _insert(db, agent_id: str, key: str, value) -> None:
    async with db.session() as session:
        session.add(AutonomySetting(agent_id=agent_id, key=key, value=value, updated_by="owner"))
        await session.commit()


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
        return [(row.key, row.old_value, row.new_value, row.actor) for row in rows]


class _NoDatabase:
    def session(self):
        raise AssertionError("the store opened a session")


# ---- start ----------------------------------------------------------------------------------------------------


async def test_with_the_flag_off_load_reads_nothing_and_changes_nothing(agent_id):
    settings = _settings(agent_id, autonomy_settings_enabled=False, autonomy_ceilings="max_turns=5")
    before = settings.model_dump()
    store = AutonomyStore(_NoDatabase(), settings)
    await store.load()
    assert settings.model_dump() == before
    assert tool_guard.current() is None


async def test_with_no_row_load_leaves_every_limit_the_hosts(db, agent_id, cleanup):
    settings = _settings(agent_id, max_turns=600, subtask_tool_call_limit=50)
    before = settings.model_dump()
    store = AutonomyStore(db, settings)
    await store.load()
    assert settings.model_dump() == before
    assert {limit.key: store.source(limit.key) for limit in LIMITS} == {limit.key: "host" for limit in LIMITS}
    guard = tool_guard.current()
    assert guard is not None and guard.denied == frozenset() and guard.locked == frozenset()


async def test_load_applies_the_stored_values_and_skips_each_bad_one(db, agent_id, cleanup, caplog):
    caplog.set_level(logging.WARNING)
    for key, value in [
        ("subtask_tool_call_limit", 80),  # good
        ("intention_root_ttl_hours", 24),  # good, a float field
        ("max_turns", 4),  # below the range
        ("continuation_max_depth", "3"),  # not a number
        ("continuation_stall_limit", 2.0),  # not a whole number
        ("continuation_max_turns_per_root", True),  # a boolean
        ("goals_queue_headroom", 1),  # not a limit the owner may change
        ("continuation_max_spawns_per_root", 25),  # above the ceiling below
    ]:
        await _insert(db, agent_id, key, value)
    settings = _settings(agent_id, autonomy_ceilings="continuation_max_spawns_per_root=20")
    store = AutonomyStore(db, settings)
    await store.load()
    assert settings.subtask_tool_call_limit == 80
    assert settings.intention_root_ttl_hours == 24.0 and isinstance(settings.intention_root_ttl_hours, float)
    assert (settings.max_turns, settings.continuation_max_depth, settings.continuation_stall_limit) == (10, 3, 2)
    assert (settings.continuation_max_turns_per_root, settings.continuation_max_spawns_per_root) == (8, 12)
    assert store.owner == {"subtask_tool_call_limit": 80, "intention_root_ttl_hours": 24}
    skipped = [r.getMessage() for r in caplog.records if r.name == store_module.__name__]
    assert len(skipped) == 6
    for key in (
        "max_turns",
        "continuation_max_depth",
        "continuation_stall_limit",
        "continuation_max_turns_per_root",
        "continuation_max_spawns_per_root",
        "goals_queue_headroom",
    ):
        assert any(key in message for message in skipped), key


async def test_load_skips_both_time_limits_when_they_break_the_cross_rule(db, agent_id, cleanup):
    await _insert(db, agent_id, "subtask_default_timeout", 3000)
    await _insert(db, agent_id, "subtask_max_timeout", 2000)
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    assert (settings.subtask_default_timeout, settings.subtask_max_timeout) == (600, 3600)
    assert store.owner == {}


async def test_rows_are_the_agents_own(db, agent_id, cleanup):
    other = f"{agent_id}-other"
    await _insert(db, other, "subtask_tool_call_limit", 99)
    try:
        settings = _settings(agent_id)
        await AutonomyStore(db, settings).load()
        assert settings.subtask_tool_call_limit == 20
    finally:
        async with db.session() as session:
            await session.execute(delete(AutonomySetting).where(AutonomySetting.agent_id == other))
            await session.commit()


async def test_an_env_value_above_its_ceiling_is_lowered_to_it_with_one_warning(db, agent_id, cleanup, caplog):
    caplog.set_level(logging.WARNING)
    settings = _settings(agent_id, subtask_tool_call_limit=80, autonomy_ceilings="subtask_tool_call_limit=60")
    store = AutonomyStore(db, settings)
    assert settings.subtask_tool_call_limit == 80  # nothing is applied before load
    await store.load()
    assert settings.subtask_tool_call_limit == 60
    assert store.source("subtask_tool_call_limit") == "clamped"
    assert (store.host["subtask_tool_call_limit"], store.baseline["subtask_tool_call_limit"]) == (80, 60)
    warnings = [r for r in caplog.records if "subtask_tool_call_limit" in r.getMessage()]
    assert len(warnings) == 1
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_limit("subtask_tool_call_limit", 61, "owner")
    assert refused.value.status == 409 and "60" in str(refused.value)
    await store.set_limit("subtask_tool_call_limit", 40, "owner")
    assert await store.clear_limit("subtask_tool_call_limit", "owner") is True
    assert settings.subtask_tool_call_limit == 60  # back to the host's value as the ceiling allows it


# ---- changes ----------------------------------------------------------------------------------------------------


async def test_a_change_is_written_with_its_record_and_applied(db, agent_id, cleanup):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    await store.set_limit("subtask_tool_call_limit", 50, "proxy")
    await store.set_limit("subtask_tool_call_limit", 70, "owner")
    assert settings.subtask_tool_call_limit == 70 and store.source("subtask_tool_call_limit") == "owner"
    assert await _rows(db, agent_id) == {"subtask_tool_call_limit": 70}
    assert await _log(db, agent_id) == [
        ("subtask_tool_call_limit", None, 50, "proxy"),
        ("subtask_tool_call_limit", 50, 70, "owner"),
    ]
    assert await store.clear_limit("subtask_tool_call_limit", "owner") is True
    assert settings.subtask_tool_call_limit == 20 and store.source("subtask_tool_call_limit") == "host"
    assert await _rows(db, agent_id) == {}
    assert (await _log(db, agent_id))[-1] == ("subtask_tool_call_limit", 70, None, "owner")
    # Clearing what is not set writes nothing.
    assert await store.clear_limit("subtask_tool_call_limit", "owner") is False
    assert len(await _log(db, agent_id)) == 3
    changes = await store.changes()
    assert [c.new for c in changes] == [None, 70, 50]
    last = await store.last_changes(["subtask_tool_call_limit", "max_turns"])
    assert set(last) == {"subtask_tool_call_limit"} and last["subtask_tool_call_limit"].old == 70


async def test_a_failed_record_leaves_no_row_and_no_change(db, agent_id, cleanup, monkeypatch):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()

    def broken_record(key, old, new, actor):
        # A record the table's CHECK refuses when the transaction commits, after the setting row was written.
        return AutonomySettingLog(agent_id=agent_id, key="k" * 301, old_value=old, new_value=new, actor=actor)

    monkeypatch.setattr(store, "_record", broken_record)
    with pytest.raises(Exception, match="check constraint"):  # the database's own error
        await store.set_limit("subtask_tool_call_limit", 50, "owner")
    assert settings.subtask_tool_call_limit == 20 and store.owner == {}
    assert await _rows(db, agent_id) == {}
    with pytest.raises(Exception, match="check constraint"):
        await store.set_tool("web_search", "denied", "owner")
    assert tool_guard.current().denied == frozenset()
    async with db.session() as session:
        assert (await session.execute(select(ToolGuardRow).where(ToolGuardRow.agent_id == agent_id))).first() is None


@pytest.mark.parametrize(
    ("key", "value", "status"),
    [
        ("max_turns", 4, 400),
        ("max_turns", 1001, 400),
        ("max_turns", 50.0, 400),
        ("max_turns", True, 400),
        ("max_turns", "50", 400),
        ("nope", 5, 404),
        ("goals_queue_headroom", 1, 404),
    ],
)
async def test_a_refused_change_writes_nothing(db, agent_id, cleanup, key, value, status):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_limit(key, value, "owner")
    assert refused.value.status == status
    assert await _rows(db, agent_id) == {} and await _log(db, agent_id) == []
    assert settings.max_turns == 10


async def test_the_cross_rule_refuses_a_default_above_the_largest(db, agent_id, cleanup):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_limit("subtask_default_timeout", 4000, "owner")  # the largest is 3,600
    assert refused.value.status == 409 and "3,600" in str(refused.value)
    await store.set_limit("subtask_max_timeout", 5000, "owner")
    await store.set_limit("subtask_default_timeout", 4000, "owner")
    # Returning the largest to the host's 3,600 would put the default above it.
    with pytest.raises(AutonomyRefused) as refused:
        await store.clear_limit("subtask_max_timeout", "owner")
    assert refused.value.status == 409
    assert (settings.subtask_default_timeout, settings.subtask_max_timeout) == (4000, 5000)


async def test_a_host_whose_own_time_limits_disagree_can_still_change_another_limit(db, agent_id, cleanup, caplog):
    caplog.set_level(logging.WARNING)
    settings = _settings(agent_id, subtask_default_timeout=4000, subtask_max_timeout=3600)
    store = AutonomyStore(db, settings)
    await store.load()
    assert not [r for r in caplog.records if "cross rule" in r.getMessage()]  # no stored value: nothing skipped
    await store.set_limit("max_turns", 50, "owner")
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_limit("subtask_max_timeout", 3700, "owner")  # still below the host's default of 4,000
    assert refused.value.status == 409
    await store.set_limit("subtask_default_timeout", 3000, "owner")
    assert (settings.max_turns, settings.subtask_default_timeout) == (50, 3000)


async def test_two_changes_of_one_limit_at_once_both_land_in_order(db, agent_id, cleanup):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    await asyncio.gather(
        store.set_limit("max_turns", 100, "owner"),
        store.set_limit("max_turns", 200, "proxy"),
    )
    log = await _log(db, agent_id)
    assert len(log) == 2
    first, second = log
    assert first[1] is None and second[1] == first[2]  # each record's old value is the one before it
    assert settings.max_turns == second[2] == (await _rows(db, agent_id))["max_turns"]


async def test_two_changes_of_different_limits_at_once_both_land(db, agent_id, cleanup):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    await asyncio.gather(
        store.set_limit("max_turns", 100, "owner"),
        store.set_limit("continuation_max_depth", 4, "owner"),
    )
    assert (settings.max_turns, settings.continuation_max_depth) == (100, 4)
    assert await _rows(db, agent_id) == {"max_turns": 100, "continuation_max_depth": 4}


async def test_a_reader_sees_the_old_value_until_the_change_is_committed(db, agent_id, cleanup):
    settings = _settings(agent_id)
    gate, waiting = asyncio.Event(), asyncio.Event()

    class GatedDatabase:
        @asynccontextmanager
        async def session(self):
            async with db.session() as session:
                commit = session.commit

                async def held_commit():
                    waiting.set()
                    await gate.wait()
                    await commit()

                session.commit = held_commit
                yield session

    store = AutonomyStore(GatedDatabase(), settings)
    await store.load()
    change = asyncio.create_task(store.set_limit("subtask_tool_call_limit", 120, "owner"))
    await asyncio.wait_for(waiting.wait(), 10)
    assert settings.subtask_tool_call_limit == 20  # a turn resolving the value now reads the host's
    gate.set()
    await change
    assert settings.subtask_tool_call_limit == 120


# ---- tools --------------------------------------------------------------------------------------------------------


async def test_a_tool_switched_off_is_held_at_once_and_back_on_cleared(db, agent_id, cleanup):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    await store.set_tool("web_search", "denied", "proxy")
    assert tool_guard.current().denies("scheduled", "schedule-1", "web_search")
    await store.set_tool("web_search", "allowed", "owner")
    assert not tool_guard.current().denies("scheduled", "schedule-1", "web_search")
    await store.set_tool("web_search", "denied", "owner")
    assert await store.clear_tool("web_search", "owner") is True
    assert not tool_guard.current().denies("scheduled", "schedule-1", "web_search")
    assert await store.clear_tool("web_search", "owner") is False
    key = tool_key("web_search")
    assert key == "tool_guard:background:web_search"
    assert await _log(db, agent_id) == [
        (key, None, "denied", "proxy"),
        (key, "denied", "allowed", "owner"),
        (key, "allowed", "denied", "owner"),
        (key, "denied", None, "owner"),
    ]


@pytest.mark.parametrize(
    ("kwargs", "sentence"),
    [
        ({"setting": "ask"}, ASK_NOT_AVAILABLE),
        ({"setting": "maybe"}, SETTING_NOT_AVAILABLE),
        ({"setting": "denied", "scope": "goal_session"}, SCOPE_NOT_AVAILABLE),
        ({"setting": "allowed", "scope": "goal_session"}, SCOPE_NOT_AVAILABLE),
        ({"setting": "denied", "scope": "everywhere"}, SCOPE_UNKNOWN),
        ({"setting": "denied", "scope": ""}, SCOPE_UNKNOWN),
        ({"setting": "denied", "destructive_guard": "off"}, GUARD_NOT_AVAILABLE),
        ({"setting": "denied", "destructive_guard": "common"}, GUARD_NOT_AVAILABLE),
    ],
)
async def test_what_is_not_available_yet_is_refused_with_its_fixed_sentence(db, agent_id, cleanup, kwargs, sentence):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    setting = kwargs.pop("setting")
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_tool("web_search", setting, "owner", **kwargs)
    assert (refused.value.status, str(refused.value)) == (400, sentence)
    for kwargs, error in (
        ({"scope": "goal_session"}, SCOPE_NOT_AVAILABLE),
        ({"scope": "everywhere"}, SCOPE_UNKNOWN),
        ({"destructive_guard": "off"}, GUARD_NOT_AVAILABLE),
    ):
        with pytest.raises(AutonomyRefused) as refused:
            await store.clear_tool("web_search", "owner", **kwargs)
        assert (refused.value.status, str(refused.value)) == (400, error), kwargs
    assert await _log(db, agent_id) == []
    async with db.session() as session:
        assert (await session.execute(select(ToolGuardRow).where(ToolGuardRow.agent_id == agent_id))).first() is None


@pytest.mark.parametrize(
    ("tool", "setting", "status", "words"),
    [
        ("web_search", "ask", 400, "not available yet"),
        ("web_search", "maybe", 400, "not available yet"),
        ("resolve_intention", "denied", 400, "cannot be switched off"),
        ("submit_final_report", "denied", 400, "cannot be switched off"),
        ("bash", "denied", 409, "locked by the server"),
        ("bash", "allowed", 409, "locked by the server"),
    ],
)
async def test_a_refused_tool_setting_writes_nothing(db, agent_id, cleanup, tool, setting, status, words):
    settings = _settings(agent_id, autonomy_locked_tools="bash")
    store = AutonomyStore(db, settings)
    await store.load()
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_tool(tool, setting, "owner")
    assert refused.value.status == status and words in str(refused.value)
    assert await _log(db, agent_id) == []
    if tool == "bash":
        with pytest.raises(AutonomyRefused):
            await store.clear_tool(tool, "owner")


async def test_load_reads_the_background_settings_and_the_host_locks(db, agent_id, cleanup, caplog):
    caplog.set_level(logging.WARNING)
    async with db.session() as session:
        for scope, tool, setting in [
            ("background", "web_search", "denied"),
            ("background", "web_fetch", "allowed"),
            ("background", "send_email", "ask"),  # not a word 3a reads
            ("goal_session", "read_file", "denied"),  # not a scope 3a reads
            ("background", "resolve_intention", "denied"),  # the harness's own tool
        ]:
            session.add(ToolGuardRow(agent_id=agent_id, scope=scope, tool=tool, setting=setting, updated_by="owner"))
        await session.commit()
    settings = _settings(agent_id, autonomy_locked_tools="bash")
    store = AutonomyStore(db, settings)
    await store.load()
    guard = tool_guard.current()
    assert guard.denied == frozenset({"web_search"}) and guard.locked == frozenset({"bash"})
    assert store.tools == {"web_search": "denied", "web_fetch": "allowed"}
    skipped = [r.getMessage() for r in caplog.records if r.name == store_module.__name__]
    assert len(skipped) == 2  # each skipped row is named by its tool, never its value
    assert any("send_email" in m for m in skipped) and any("resolve_intention" in m for m in skipped)
    assert all(" ask" not in m and "denied" not in m for m in skipped)


async def test_with_the_tool_guard_off_no_guard_is_installed(db, agent_id, cleanup):
    async with db.session() as session:
        session.add(
            ToolGuardRow(agent_id=agent_id, scope="background", tool="web_search", setting="denied", updated_by="owner")
        )
        await session.commit()
    settings = _settings(agent_id, tool_guard_enabled=False, autonomy_locked_tools="bash")
    store = AutonomyStore(db, settings)
    await store.load()
    assert tool_guard.current() is None and store.locked == frozenset()


async def test_the_checks_refuse_another_scope_or_setting_and_a_tool_may_have_two_scopes(db, agent_id, cleanup):
    async def insert(scope, setting, guard="common", tool="web_search"):
        async with db.session() as session:
            await session.execute(
                text(
                    "INSERT INTO nous_system.tool_guard "
                    "(agent_id, scope, tool, setting, destructive_guard, updated_by) "
                    "VALUES (:a, :scope, :tool, :setting, :guard, 'owner')"
                ),
                {"a": agent_id, "scope": scope, "setting": setting, "guard": guard, "tool": tool},
            )
            await session.commit()

    await insert("background", "denied")
    await insert("goal_session", "ask")  # the same tool in another scope
    for scope, setting, guard in [
        ("chat", "denied", "common"),
        ("background", "maybe", "common"),
        ("background", "denied", "never"),
    ]:
        with pytest.raises(Exception, match="check"):
            await insert(scope, setting, guard, tool="web_fetch")


# ---- what the screen's card says ------------------------------------------------------------------------------------


async def test_a_limit_may_go_above_the_hosts_value_within_its_range_and_its_ceiling_wins(db, agent_id, cleanup):
    settings = _settings(
        agent_id, subtask_tool_call_limit=50, autonomy_ceilings="max_turns=700", autonomy_locked_tools="bash"
    )
    store = AutonomyStore(db, settings)
    await store.load()
    assert await store.set_limit("subtask_tool_call_limit", 150, "owner") is True  # three times the host's 50
    assert settings.subtask_tool_call_limit == 150 and store.source("subtask_tool_call_limit") == "owner"
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_limit("max_turns", 701, "owner")  # inside the range, above the ceiling
    assert refused.value.status == 409 and "700" in str(refused.value)
    with pytest.raises(AutonomyRefused) as refused:
        await store.set_tool("bash", "allowed", "owner")  # a tool the server locks stays off
    assert refused.value.status == 409
    assert tool_guard.current().denies("scheduled", "schedule-1", "bash")


async def test_a_host_value_equal_to_its_ceiling_is_not_lowered(db, agent_id, cleanup):
    settings = _settings(agent_id, subtask_tool_call_limit=40, autonomy_ceilings="subtask_tool_call_limit=40")
    store = AutonomyStore(db, settings)
    await store.load()
    assert store.clamped == frozenset() and store.source("subtask_tool_call_limit") == "host"
    assert settings.subtask_tool_call_limit == 40


# ---- a read that fails at start -------------------------------------------------------------------------------------


class _BrokenDatabase:
    """A database whose every session fails, counting the tries."""

    def __init__(self) -> None:
        self.tries = 0

    @asynccontextmanager
    async def session(self):
        self.tries += 1
        raise ConnectionError("the database is down")
        yield


async def test_a_failed_read_holds_every_tool_keeps_the_host_limits_and_refuses_changes(agent_id, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(store_module, "RETRY_FIRST_SECONDS", 3600.0)  # no second read in this test
    settings = _settings(agent_id, subtask_tool_call_limit=80, autonomy_ceilings="subtask_tool_call_limit=60")
    store = AutonomyStore(_BrokenDatabase(), settings)
    await store.load()
    try:
        assert store.loaded is False
        assert settings.subtask_tool_call_limit == 60  # the ceilings still apply
        guard = tool_guard.current()
        assert guard.hold_all and guard.denies("scheduled", "schedule-1", "web_search")
        errors = [r for r in caplog.records if r.levelno == logging.ERROR and r.name == store_module.__name__]
        assert len(errors) == 1 and "tool" in errors[0].getMessage() and "ConnectionError" in errors[0].getMessage()
        assert "background work and a tap on a companion card are held from tools" in store.not_loaded_message()
        assert guard.denies("agent_action", "s", "web_search") and not guard.denies(
            "approved_action", "s", "web_search"
        )
        for change in (
            store.set_limit("max_turns", 50, "owner"),
            store.clear_limit("max_turns", "owner"),
            store.set_tool("web_search", "denied", "owner"),
            store.clear_tool("web_search", "owner"),
        ):
            with pytest.raises(AutonomyRefused) as refused:
                await change
            assert (refused.value.status, str(refused.value)) == (503, NOT_LOADED_WRITE)
    finally:
        await store.close()
    assert store._retry is None


async def test_a_failed_read_with_the_tool_guard_off_says_so_and_installs_no_guard(agent_id, monkeypatch):
    monkeypatch.setattr(store_module, "RETRY_FIRST_SECONDS", 3600.0)
    store = AutonomyStore(_BrokenDatabase(), _settings(agent_id, tool_guard_enabled=False))
    await store.load()
    try:
        assert store.loaded is False and tool_guard.current() is None
        assert store.not_loaded_message() == (
            "The saved settings could not be read; every limit is the server's own value until they can."
        )
    finally:
        await store.close()


async def test_the_read_is_tried_again_with_a_growing_wait_until_it_works(db, agent_id, cleanup, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(store_module, "RETRY_FIRST_SECONDS", 0.01)
    monkeypatch.setattr(store_module, "RETRY_MAX_SECONDS", 0.04)
    await _insert(db, agent_id, "max_turns", 40)
    async with db.session() as session:
        session.add(
            ToolGuardRow(agent_id=agent_id, scope="background", tool="web_search", setting="denied", updated_by="owner")
        )
        await session.commit()
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def counted_sleep(delay: float) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    class FlakyDatabase:
        """Down for the first four sessions, then the real database."""

        def __init__(self) -> None:
            self.tries = 0

        @asynccontextmanager
        async def session(self):
            self.tries += 1
            if self.tries <= 4:
                raise ConnectionError("not yet")
            async with db.session() as session:
                yield session

    settings = _settings(agent_id)
    store = AutonomyStore(FlakyDatabase(), settings)
    monkeypatch.setattr(store_module, "_sleep", counted_sleep)

    async def no_copy() -> None:  # the Phase 1b copy opens a session of its own: each try is then one read's
        return None

    monkeypatch.setattr(store, "_copy_runtime_config", no_copy)
    await store.load()
    assert not store.loaded and tool_guard.current().hold_all
    try:
        for _ in range(200):
            if store.loaded:
                break
            await real_sleep(0.005)
        assert store.loaded and not tool_guard.current().hold_all
        assert tool_guard.current().denied == frozenset({"web_search"}) and settings.max_turns == 40
        assert sleeps[:4] == [0.01, 0.02, 0.04, 0.04]  # doubling, up to the most
        assert any("were read" in r.getMessage() for r in caplog.records)
        assert await store.set_limit("max_turns", 41, "owner") is True  # changes work again
    finally:
        await store.close()


# ---- the write and the apply are one unit -------------------------------------------------------------------------


class _CancelledAtClose:
    """The real database, whose session raises CancelledError as it closes, after the transaction committed."""

    def __init__(self, db) -> None:
        self._db = db

    @asynccontextmanager
    async def session(self):
        async with self._db.session() as session:
            yield session
        raise asyncio.CancelledError


async def test_a_cancel_after_the_commit_still_applies_the_change(db, agent_id, cleanup):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    store._db = _CancelledAtClose(db)
    with pytest.raises(asyncio.CancelledError):
        await store.set_limit("max_turns", 77, "owner")
    assert settings.max_turns == 77 and store.owner == {"max_turns": 77}
    with pytest.raises(asyncio.CancelledError):
        await store.set_tool("web_search", "denied", "owner")
    assert tool_guard.current().denies("scheduled", "schedule-1", "web_search")
    with pytest.raises(asyncio.CancelledError):
        await store.clear_limit("max_turns", "owner")
    assert settings.max_turns == 10 and store.owner == {}
    with pytest.raises(asyncio.CancelledError):
        await store.clear_tool("web_search", "owner")
    assert not tool_guard.current().denies("scheduled", "schedule-1", "web_search")
    assert await _rows(db, agent_id) == {}
    assert len(await _log(db, agent_id)) == 4


# Each writer: (the change, whether it applied, the rows after it). A clear first saves the value it clears.
WRITERS = {
    "set_limit": (
        lambda store: store.set_limit("max_turns", 66, "owner"),
        lambda store: store._settings.max_turns == 66 and store.owner == {"max_turns": 66},
        {"max_turns": 66},
    ),
    "clear_limit": (
        lambda store: store.clear_limit("max_turns", "owner"),
        lambda store: store._settings.max_turns == 10 and store.owner == {},
        {},
    ),
    "set_tool": (
        lambda store: store.set_tool("web_search", "denied", "owner"),
        lambda store: tool_guard.current().denies("scheduled", "s", "web_search"),
        {"web_search": "denied"},
    ),
    "clear_tool": (
        lambda store: store.clear_tool("web_search", "owner"),
        lambda store: not tool_guard.current().denies("scheduled", "s", "web_search"),
        {},
    ),
    "set_entry": (
        lambda store: store.set_entry("owner_addresses", ["dana@example.com"], "owner", confirm=True),
        lambda store: store._settings.owner_addresses == ("dana@example.com",),
        {"owner_addresses": ["dana@example.com"]},
    ),
    "clear_entry": (
        lambda store: store.clear_entry("owner_addresses", "owner"),
        lambda store: store._settings.owner_addresses == (),
        {},
    ),
}


async def _saved_before(store: AutonomyStore, writer: str) -> None:
    if writer == "clear_limit":
        assert await store.set_limit("max_turns", 66, "owner") is True
    if writer == "clear_tool":
        assert await store.set_tool("web_search", "denied", "owner") is True
    if writer == "clear_entry":
        assert await store.set_entry("owner_addresses", ["dana@example.com"], "owner", confirm=True) is True


async def _tool_rows(db, agent_id: str) -> dict:
    async with db.session() as session:
        rows = (await session.execute(select(ToolGuardRow).where(ToolGuardRow.agent_id == agent_id))).scalars()
        return {row.tool: row.setting for row in rows}


@pytest.mark.parametrize("writer", list(WRITERS))
async def test_a_request_cancelled_during_the_commit_still_lands_whole(db, agent_id, cleanup, writer):
    change, applied, rows = WRITERS[writer]
    settings = _settings(agent_id)
    gate, waiting = asyncio.Event(), asyncio.Event()

    class GatedDatabase:
        @asynccontextmanager
        async def session(self):
            async with db.session() as session:
                commit = session.commit

                async def held_commit():
                    waiting.set()
                    await gate.wait()
                    await commit()

                session.commit = held_commit
                yield session

    store = AutonomyStore(db, settings)
    await store.load()
    await _saved_before(store, writer)
    store._db = GatedDatabase()
    request = asyncio.create_task(change(store))
    await asyncio.wait_for(waiting.wait(), 10)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    gate.set()
    for _ in range(500):
        if applied(store):
            break
        await asyncio.sleep(0.01)
    assert applied(store)
    saved = await _tool_rows(db, agent_id) if "tool" in writer else await _rows(db, agent_id)
    assert saved == rows


class _RaisesAtCommit:
    """The real database, whose commit raises: after the transaction committed (``landed``) or before it."""

    def __init__(self, db, *, landed: bool, reads: bool = True) -> None:
        self._db = db
        self._landed = landed
        self._reads = reads
        self.commits = 0

    @asynccontextmanager
    async def session(self):
        if self.commits and not self._reads:
            raise ConnectionError("the database is down")
        async with self._db.session() as session:
            commit = session.commit

            async def raising_commit():
                self.commits += 1
                if self._landed:
                    await commit()
                raise ConnectionError("the connection was lost")

            session.commit = raising_commit
            yield session


@pytest.mark.parametrize("writer", list(WRITERS))
async def test_a_commit_that_lands_and_then_raises_applies_what_the_database_holds(
    db, agent_id, cleanup, caplog, writer
):
    change, applied, rows = WRITERS[writer]
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    await _saved_before(store, writer)
    caplog.clear()
    caplog.set_level(logging.INFO)
    store._db = _RaisesAtCommit(db, landed=True)
    with pytest.raises(ConnectionError):
        await change(store)
    assert applied(store)
    saved = await _tool_rows(db, agent_id) if "tool" in writer else await _rows(db, agent_id)
    assert saved == rows
    lines = [r.getMessage() for r in caplog.records if r.name == store_module.__name__]
    assert len(lines) == 1 and "ConnectionError" in lines[0] and "what the database holds" in lines[0]
    assert store.loaded is True


@pytest.mark.parametrize("writer", list(WRITERS))
async def test_a_commit_that_raises_before_it_lands_changes_nothing(db, agent_id, cleanup, writer):
    change, applied, _rows_after = WRITERS[writer]
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    await _saved_before(store, writer)
    before = (settings.max_turns, dict(store.owner), dict(store.tools), tool_guard.current())
    store._db = _RaisesAtCommit(db, landed=False)
    with pytest.raises(ConnectionError):
        await change(store)
    assert not applied(store)
    assert (settings.max_turns, store.owner, store.tools) == before[:3]
    assert tool_guard.current().denied == before[3].denied


@pytest.mark.parametrize("writer", ["set_limit", "set_tool"])
async def test_a_commit_that_raises_and_cannot_be_read_back_holds_until_the_read_works(
    db, agent_id, cleanup, caplog, monkeypatch, writer
):
    monkeypatch.setattr(store_module, "RETRY_FIRST_SECONDS", 3600.0)  # no second read in this test
    change, _applied, _rows_after = WRITERS[writer]
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    caplog.clear()
    caplog.set_level(logging.INFO)
    store._db = _RaisesAtCommit(db, landed=True, reads=False)
    try:
        with pytest.raises(ConnectionError):
            await change(store)
        assert store.loaded is False and tool_guard.current().hold_all
        assert settings.max_turns == 10 and store.owner == {}  # the host's value until the read works
        assert store._retry is not None and not store._retry.done()
        lines = [r.getMessage() for r in caplog.records if r.name == store_module.__name__]
        assert len(lines) == 1 and "could not be read back" in lines[0]
        with pytest.raises(AutonomyRefused):
            await store.set_limit("max_turns", 20, "owner")
    finally:
        await store.close()


async def test_saving_the_value_already_saved_writes_nothing(db, agent_id, cleanup):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    assert await store.set_limit("max_turns", 50, "owner") is True
    assert await store.set_limit("max_turns", 50, "proxy") is False
    assert await store.set_tool("web_search", "denied", "owner") is True
    assert await store.set_tool("web_search", "denied", "proxy") is False
    assert [row[3] for row in await _log(db, agent_id)] == ["owner", "owner"]


async def test_the_record_is_this_agents_and_can_be_read_by_kind_and_length(db, agent_id, cleanup):
    other = f"{agent_id}-other"
    store = AutonomyStore(db, _settings(agent_id))
    await store.load()
    for n in range(3):
        await store.set_limit("max_turns", 20 + n, "owner")
    await store.set_tool("web_search", "denied", "owner")
    async with db.session() as session:
        session.add(AutonomySettingLog(agent_id=other, key="max_turns", old_value=None, new_value=99, actor="owner"))
        await session.commit()
    try:
        assert [c.new for c in await store.changes()] == ["denied", 22, 21, 20]
        assert (await store.last_changes(["max_turns"]))["max_turns"].new == 22  # not the other agent's newer row
        assert [c.new for c in await store.changes(kind="limits")] == [22, 21, 20]
        assert [c.key for c in await store.changes(kind="tools")] == ["tool_guard:background:web_search"]
        assert [c.new for c in await store.changes(2)] == ["denied", 22]
        assert len(await store.changes(10_000)) == 4
        async with db.session() as session:
            for n in range(store_module.LOG_MAX + 5):
                session.add(
                    AutonomySettingLog(agent_id=agent_id, key="max_turns", old_value=n, new_value=n + 1, actor="owner")
                )
            await session.commit()
        assert len(await store.changes(10_000)) == store_module.LOG_MAX  # never more than the most a read lists
    finally:
        async with db.session() as session:
            await session.execute(delete(AutonomySettingLog).where(AutonomySettingLog.agent_id == other))
            await session.commit()


# ---- a locked name that matches no tool ---------------------------------------------------------------------------


def test_a_locked_name_that_matches_no_tool_is_named_in_one_warning(agent_id, caplog):
    caplog.set_level(logging.WARNING)
    settings = _settings(agent_id, autonomy_locked_tools="bash,no_such_tool,mcp__notes__search,also_unknown")
    store = AutonomyStore(_NoDatabase(), settings)
    assert store.warn_unknown_locks(lambda name: name == "bash") == ["also_unknown", "no_such_tool"]
    lines = [r.getMessage() for r in caplog.records if r.name == store_module.__name__]
    assert len(lines) == 1
    assert "also_unknown" in lines[0] and "no_such_tool" in lines[0]
    assert "bash" not in lines[0] and "mcp__" not in lines[0]  # an MCP server may connect later
    caplog.clear()
    assert store.warn_unknown_locks(lambda name: True) == []
    assert not caplog.records


async def test_team_time_limit_is_live_and_independent_of_spawn_time(db, agent_id, cleanup):
    settings = _settings(agent_id)
    store = AutonomyStore(db, settings)
    await store.load()
    assert settings.team_task_max_minutes == 180
    for minutes in (60, 360):
        await store.set_limit("team_task_max_minutes", minutes, "owner")
        assert settings.team_task_max_minutes == minutes
        assert settings.subtask_max_timeout == 3600
    for minutes in (59, 361):
        with pytest.raises(AutonomyRefused):
            await store.set_limit("team_task_max_minutes", minutes, "owner")
    await store.clear_limit("team_task_max_minutes", "owner")
    assert settings.team_task_max_minutes == 180
