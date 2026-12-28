"""Settings to UI, Phase 0a: the gate on ``registry.SETTINGS``. A key the owner may store must be a real field that no
component copies before the store load or at start (unless it is registered ``restart``), that no fresh ``Settings()``
reads, and that is not a host control. The registry is empty, so the mutation tests inject keys and expect each
refused. Only field NAMES are ever compared or printed: the Settings object is kept out of every assert."""

from __future__ import annotations

import asyncio
import threading
import uuid
from typing import Any

import annotated_types
import pytest
from conftest import USE_POSTGRES

import nous.main as main
from nous.autonomy import registry
from nous.autonomy.registry import ENTRIES, LIMITS, NEVER_REGISTER, Setting
from nous.config import Settings
from nous.runtime_config import RuntimeConfig
from tests import settings_reads
from tests.settings_reads import FIELDS, problems, scan

_RECORDED: set[str] = set()
_RECORDING = [False]


class _RecordingSettings(Settings):
    """Notes the name of every field read once recording is on (construction's own validator reads are not)."""

    def __getattribute__(self, name: str) -> Any:
        if _RECORDING[0] and name in FIELDS:
            _RECORDED.add(name)
        return super().__getattribute__(name)


def _in_a_thread(scenario: Any) -> None:
    """Run ``scenario()`` on an event loop of its own, off the test's thread (as ``test_autonomy_boot.py`` does)."""
    raised: list[BaseException] = []

    def target() -> None:
        try:
            asyncio.run(scenario())
        except BaseException as exc:  # noqa: BLE001 - raised again in the test's thread
            raised.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(120)
    assert not thread.is_alive(), "create_components had not reached the store load after 120s"
    if raised:
        raise raised[0]


class _StoreLoad(Exception):
    """Raised where the store load would start."""


# A second probe run with the switches that gate route building and the pre-load steps on: a read behind a switch
# that is off in both runs is not seen (the AST scan and the runtime test per key cover the rest).
_SWITCHES_ON = {
    "goals_enabled": True,
    "a2ui_enabled": True,
    "mcp_client_enabled": True,
    "continuation_enabled": True,
    "intentions_enabled": True,
    "result_inbox_enabled": True,
    "autonomy_settings_enabled": True,
    "tool_guard_enabled": True,
    "attachments_enabled": True,
}


def _probe_settings(**switches: bool) -> _RecordingSettings:
    return _RecordingSettings(
        _env_file=None,
        ANTHROPIC_API_KEY="test-key",
        agent_id=f"test-settings-gate-{uuid.uuid4().hex[:8]}",
        **switches,
    )


def _probe(*, through_components: bool, **switches: bool) -> set[str]:
    """Field names read by ``main()`` and ``build_app`` and, with ``through_components``, by ``create_components`` up to
    ``_load_autonomy`` (real Postgres; migrations and the RuntimeConfig load are skipped, their arguments still
    read)."""
    settings = _probe_settings(**switches)
    apps: list[Any] = []
    databases: list[Any] = []

    async def no_migrations(engine: Any) -> None:
        return None

    async def no_config_load(self: Any, session: Any, agent_id: str | None = None) -> None:
        return None

    real_rollback = main.continuation.rollback_at_startup
    rollback_failed: list[str] = []

    async def rollback(*args: Any, **kwargs: Any) -> Any:
        # main swallows a rollback failure, which would also hide the reads after it
        try:
            return await real_rollback(*args, **kwargs)
        except Exception as exc:
            rollback_failed.append(type(exc).__name__)
            raise

    async def store_load(settings: Any, database: Any) -> None:
        databases.append(database)
        raise _StoreLoad

    async def components() -> None:
        try:
            with pytest.raises(_StoreLoad):
                await main.create_components(settings)
        finally:
            for database in databases:
                await database.disconnect()

    _RECORDED.clear()
    _RECORDING[0] = True
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(main, "Settings", lambda: settings)
            mp.setattr(main, "configure_logging", lambda level: None)
            mp.setattr(main.uvicorn, "run", lambda app, **kwargs: apps.append(app))
            mp.setattr(main, "run_migrations", no_migrations)
            mp.setattr(RuntimeConfig, "load_from_db", no_config_load)
            mp.setattr(main, "_load_autonomy", store_load)
            mp.setattr(main.continuation, "rollback_at_startup", rollback)
            main.main()
            assert len(apps) == 1
            if through_components:
                _in_a_thread(components)
                assert len(databases) == 1, "create_components never reached the store load"
                assert rollback_failed == [], "the continuation rollback failed (is the test database migrated?)"
    finally:
        _RECORDING[0] = False
    return set(_RECORDED)


@pytest.fixture(scope="module")
def found() -> settings_reads.Scan:
    return scan()


@pytest.fixture(scope="module")
def preload() -> set[str]:
    """The "may not be stored" set: read before the store load. Without Postgres only main() and build_app run."""
    return _probe(through_components=USE_POSTGRES) | _probe(through_components=USE_POSTGRES, **_SWITCHES_ON)


def _gate(found: settings_reads.Scan, preload: set[str]) -> dict[str, list[str]]:
    return problems(registry.SETTINGS, found, preload)  # read at call time, so a test can inject keys


@pytest.mark.postgres_only
def test_registered_settings_are_read_live(found, preload):
    assert {"db_lock_timeout_seconds", "result_memory_enabled"} <= preload  # create_components before the load ran
    assert _gate(found, preload) == {}


# --- what the scan and the probe find in today's code --------------------------------------------------------------


def test_the_scan_reports_known_reads(found):
    def why(key: str) -> set[str]:
        return {r.start for r in found.reads if r.field == key}

    assert "copied to self" in why("dag_tick_timeout")  # HeartbeatRunner._dag_loop: self._x = settings.X
    assert "in __init__" in why("cache_break_detection_enabled")
    assert "in main.py at start" in why("db_lock_timeout_seconds")
    for key in (
        "subtask_workers",
        "decision_sweep_interval",
        "event_loop_watchdog_timeout_seconds",
        "reader_db_password",
    ):
        assert "in a start-style function" in why(key), key
    assert "config.py property/validator" in why("goal_tool_grants_enabled")
    # f-string getattr resolved to its fields: rest.py's heartbeat config, pending_filter's heartbeat_pending_*
    assert any(
        r.func == "create_app._read_heartbeat_config" for r in found.reads if r.field == "heartbeat_tick_interval"
    )
    assert any(
        r.func.startswith("PendingFilterConfig.from_settings")
        for r in found.reads
        if r.field == "heartbeat_pending_kind_mode"
    )
    # only other processes and CLIs build their own Settings; the search resolvers and DAG validators take the
    # registered shared one (shared_settings() or Settings()), and main() builds the shared one itself
    assert {site for sites in found.fresh.values() for site in sites} == {
        "nous/goals/seed.py::main",
        "nous/handlers/chat_repair.py::_run",
        "nous/mcp_client/seed.py::main",
        "nous/observability/action_check_report.py::main",
        "nous/observability/task_score_job.py::_run",
        "nous/peers/evaluate.py::run",  # separate operator CLI, never an application startup
        "nous/telegram_bot.py::main",
    }
    assert "nous/telegram_bot.py::main" in found.fresh["attachments_enabled"]
    # the DAG validators' reads off the shared object are recorded, as reads at each use
    assert any(
        r.func == "DAGCreateRequest.validate_dag" and not r.start
        for r in found.reads
        if r.field == "dag_workspace_safety_enabled"
    )


def test_every_dynamic_getattr_is_resolved_or_allowlisted(found):
    assert found.dynamic == []
    assert set(found.allowed) == settings_reads.DYNAMIC_ALLOWLIST  # no stale allowlist entry


def test_never_register_names_are_fields_or_not_yet_added():
    assert NEVER_REGISTER - FIELDS == {"settings_locked"}  # a field when host locks come


def test_the_probe_sees_reads_in_main_and_build_app(preload):
    assert {"log_level", "host", "port", "mcp_enabled", "agent_name", "model"} <= preload  # main()
    assert {"goals_enabled", "a2ui_enabled", "mcp_client_enabled"} <= preload  # build_app's route builders


# --- the gate refuses each kind of bad key --------------------------------------------------------------------------


def _inject(monkeypatch: pytest.MonkeyPatch, *settings: Setting) -> None:
    monkeypatch.setattr(registry, "SETTINGS", settings)


def test_the_gate_refuses_each_bad_key(monkeypatch, found, preload):
    _inject(
        monkeypatch,
        Setting("cache_break_detection_enabled"),  # copied in __init__, registered live
        Setting("tool_guard_enabled"),  # NEVER_REGISTER
        Setting("scorer_agent_logins"),  # read by a fresh Settings() (the scoring job)
        Setting("mcp_enabled"),  # read before the load (main())
        Setting("a2ui_compose_max_per_hour", applies="restart"),  # restart, but nothing copies it
        Setting("embedding_cache_size"),  # its env variable is read straight from the process env
        Setting("no_such_field"),
    )
    refused = _gate(found, preload)
    assert set(refused) == {s.key for s in registry.SETTINGS}
    assert "copied at start" in refused["cache_break_detection_enabled"][0]
    assert "NEVER_REGISTER" in refused["tool_guard_enabled"][0]
    assert "fresh Settings()" in refused["scorer_agent_logins"][0]
    assert any("before the store load" in w for w in refused["mcp_enabled"])
    assert "applies=restart but nothing copies it at start" in refused["a2ui_compose_max_per_hour"]
    assert any("env variable is named" in w for w in refused["embedding_cache_size"])
    assert refused["no_such_field"][0] == "not a Settings field"


def test_the_gate_takes_a_live_key_and_a_restart_key(monkeypatch, found, preload):
    """The control: the gate is not refusing everything. A restart key that something copies at start is taken (the
    store saves it and applies it only at the next start)."""
    _inject(
        monkeypatch, Setting("a2ui_compose_max_per_hour"), Setting("cache_break_detection_enabled", applies="restart")
    )
    assert _gate(found, preload) == {}


def test_the_gate_refuses_a_restart_key_that_is_also_written_live(monkeypatch, found, preload):
    # mutant: a restart key kept in RUNTIME_CONFIG_KEYS (the store writes it there too) or given an on_apply hook (it
    # would be pushed to the running check), so the running value and the saved one would mix
    _inject(
        monkeypatch,
        Setting("vector_weight", "x", "", 0, 1, applies="restart"),
        Setting("heartbeat_health_interval", "x", "", 60, 600, applies="restart"),
    )
    refused = _gate(found, preload)
    for key in ("vector_weight", "heartbeat_health_interval"):
        assert "applies=restart but it is also written live (RUNTIME_CONFIG_KEYS or an on_apply hook)" in refused[key]


def test_the_gate_refuses_a_restart_key_a_validator_reads(monkeypatch, found, preload):
    # mutant: a restart key checked by a validator: a live save is validated with the next start's restart values, so
    # the pair that runs would never be checked together
    assert {"tinyhippo_alpha", "continuation_debounce_seconds"} <= found.validated  # field and model validators
    _inject(
        monkeypatch,
        Setting("tinyhippo_alpha", "x", "", 0, 1, applies="restart"),
        Setting("continuation_debounce_seconds", "x", "", 0, 60, applies="restart"),
    )
    refused = _gate(found, preload)
    for key in ("tinyhippo_alpha", "continuation_debounce_seconds"):
        assert "applies=restart but a Settings validator reads it" in refused[key]
    src = (
        "class Settings:\n"
        "    @field_validator('mmr_enabled')\n    def a(cls, v, info):\n        return info.data['rrf_k'] or v\n"
        "    @model_validator(mode='after')\n    def b(self):\n        return self.vector_weight\n"
    )
    assert settings_reads._validator_reads(src) == {"mmr_enabled", "rrf_k", "vector_weight"}


def test_the_gate_refuses_what_the_1a_store_cannot_hold(monkeypatch, found, preload):
    assert {"temporal_intervals_enabled", "programmatic_tools_timeout"} <= found.forced  # validators write them
    _inject(
        monkeypatch,
        Setting("a2ui_compose_max_per_hour", applies="next_turn"),  # not at_once
        Setting("programmatic_tools_timeout"),  # a validator writes it
        Setting("relevance_min_results"),  # a dict
        Setting("heart_rrf_penalty_limit"),  # int | None
    )
    refused = _gate(found, preload)
    assert refused["a2ui_compose_max_per_hour"] == [
        "applies=next_turn: the store sets keys at once or at the next start only"
    ]
    assert "written by a Settings validator (a cascade)" in refused["programmatic_tools_timeout"]
    assert any("is not bool, int, float, str or a Literal" in w for w in refused["relevance_min_results"])
    assert any("is not bool, int, float, str or a Literal" in w for w in refused["heart_rrf_penalty_limit"])


def test_the_hook_and_env_name_exemptions_are_per_key_and_site(monkeypatch, found, preload):
    """Phase 1b: the two hooked check intervals pass, while another check's interval copied in the same file and
    another field named in the search resolvers' cache key are still refused."""
    _inject(
        monkeypatch,
        Setting("heartbeat_health_interval", "x", "", 60, 600),
        Setting("vector_weight", "x", "", 0, 1),
        Setting("heartbeat_email_interval", "x", "", 60, 600),  # EmailCheck.__init__ copies it, and no hook moves it
        Setting("hybrid_search_keyword_enabled", "x"),  # named in the same cache key, not exempted
    )
    refused = _gate(found, preload)
    assert set(refused) == {"heartbeat_email_interval", "hybrid_search_keyword_enabled"}
    assert any("EmailCheck.__init__" in w for w in refused["heartbeat_email_interval"])
    assert any("nous/heart/search.py" in w for w in refused["hybrid_search_keyword_enabled"])


def _row_problems(rows: tuple[Setting, ...]) -> dict[str, str]:
    """Why a registered row is not fit for the screen: no label or one above six words, no help (the field's
    description), a number without a range or with one outside the field's own bounds, or a key that is also a limit or
    an entry."""
    others = {limit.key for limit in LIMITS} | {entry.key for entry in ENTRIES}
    out = {}
    for row in rows:
        field = Settings.model_fields[row.key]
        if not row.label or len(row.label.split()) > 6:
            out[row.key] = "label"
        elif row.key in others:
            out[row.key] = "also a limit or an entry"
        elif not field.description:
            out[row.key] = "help"
        elif field.annotation in (int, float):
            bounds = {type(m).__name__: m for m in field.metadata if isinstance(m, annotated_types.BaseMetadata)}
            if row.low is None or row.high is None or row.low > row.high:
                out[row.key] = "range"
            elif ("Ge" in bounds and row.low < bounds["Ge"].ge) or ("Gt" in bounds and row.low <= bounds["Gt"].gt):
                out[row.key] = "low below the field's bound"
            elif ("Le" in bounds and row.high > bounds["Le"].le) or ("Lt" in bounds and row.high >= bounds["Lt"].lt):
                out[row.key] = "high above the field's bound"
    return out


def test_registered_rows_have_words_and_ranges():
    assert _row_problems(registry.SETTINGS) == {}
    assert len({row.key for row in registry.SETTINGS}) == len(registry.SETTINGS)


def test_the_row_check_refuses_each_bad_row():
    assert _row_problems(
        (
            Setting("mmr_enabled"),  # no label
            Setting("rrf_k", "Seven words is one word too many"),
            Setting("tool_guard_enabled", "Guard"),  # no description
            Setting("max_turns", "Turns", "turns", 1, 10),  # a limit
            Setting("cross_encoder_max_candidates", "Results"),  # no range
            Setting("fact_format_max_chars", "Cap", "characters", 10, 100),  # ge=50
            Setting("graph_associative_edge_multiplier", "Weight", "", 0.0, 1.0),  # gt=0
            Setting("graph_inferred_edge_penalty", "Weight", "", 0.0, 2.0),  # le=1
        )
    ) == {
        "mmr_enabled": "label",
        "rrf_k": "label",
        "tool_guard_enabled": "help",
        "max_turns": "also a limit or an entry",
        "cross_encoder_max_candidates": "range",
        "fact_format_max_chars": "low below the field's bound",
        "graph_associative_edge_multiplier": "low below the field's bound",
        "graph_inferred_edge_penalty": "high above the field's bound",
    }


@pytest.mark.postgres_only
def test_the_gate_refuses_a_key_read_in_create_components_before_the_load(monkeypatch, found, preload):
    _inject(monkeypatch, Setting("db_lock_timeout_seconds", applies="restart"))
    assert "read before the store load" in _gate(found, preload)["db_lock_timeout_seconds"]


# --- the scan's rules on a small source -----------------------------------------------------------------------------

_SOURCE = """
import functools
from nous.config import Settings


@functools.lru_cache(maxsize=1)
def cached():
    return settings.rrf_k


def pending(name):
    return getattr(settings, f"heartbeat_pending_{name}_mode")


def unknown(key):
    return getattr(settings, key)


class Loop:
    def __init__(self, settings):
        self._settings = settings
        self._turns = settings.max_turns

    async def run(self):
        every = self._settings.vector_weight
        while not self._stopped:
            limit = self._settings.subtask_tool_call_limit
            await sleep(every + limit)

    def tick(self):
        self._seen = self._settings.dag_tick_timeout
        return lambda: self._settings.max_turns


def spawn():
    env = {"X": str(settings.model)}


def fresh_reader():
    return Settings().temporal_said_date_enabled


def shared_reader():
    return (shared_settings() or Settings()).rrf_k


class EarlyCopy:
    def __init__(self):
        self.k = (shared_settings() or Settings()).vector_weight  # may run before the registration


@lru_cache
def cached_copy():
    return (shared_settings() or Settings()).cross_encoder_enabled


def not_or():
    return (shared_settings() and Settings()).mmr_enabled


LIMIT = settings.web_search_daily_limit


def build_routes(settings):
    agent = settings.agent_id

    async def handler(request):
        return agent

    return handler


class Pool:
    async def start(self):
        for _ in range(self._settings.subtask_workers):
            pass
        if self._settings.subtask_payload_schema_enabled:
            register()
        while not self._stopped:
            await sleep(self._settings.subtask_default_timeout)
        logger.info("started (idle=%d)", self._settings.sleep_timeout)


def build_prompt(settings):
    return settings.email_content_gate


def launch(settings):
    subprocess.run(["x"], env={"A": str(settings.email_max_attachment_mb)})


def from_env():
    return os.environ.get("NOUS_EMAIL_MAX_PER_HOUR")
"""


def test_the_scan_rules_on_a_small_source(monkeypatch):
    found = scan({"nous/x.py": _SOURCE})

    def why(key: str) -> set[str]:
        return {r.start for r in found.reads if r.field == key}

    assert why("rrf_k") == {"in a cached function"}
    assert why("max_turns") == {"in __init__", ""}  # the lambda is a getter: read when called
    assert why("vector_weight") == {"captured before a loop"}
    assert why("subtask_tool_call_limit") == {""}  # read inside the loop, at each pass
    assert why("dag_tick_timeout") == {"copied to self"}
    assert why("model") == {"handed to an env"}
    assert why("web_search_daily_limit") == {"at import"}
    assert why("agent_id") == {"in a start-style function"}  # the route handler reads the local
    assert why("subtask_workers") == why("subtask_payload_schema_enabled") == {"in a start-style function"}
    assert why("subtask_default_timeout") == {""}  # read at each pass of the loop
    assert why("sleep_timeout") == {""}  # only logged at start
    assert why("email_content_gate") == {""}  # a per-call builder
    assert why("email_max_attachment_mb") == {"handed to an env"}
    assert dict(found.env_named) == {"email_max_per_hour": {"nous/x.py"}}
    assert (
        {r.field for r in found.reads if r.func == "pending"}
        == {f for f in FIELDS if f.startswith("heartbeat_pending_") and f.endswith("_mode")}
        != set()
    )
    assert dict(found.fresh) == {
        "temporal_said_date_enabled": {"nous/x.py::fresh_reader"},
        "vector_weight": {"nous/x.py::EarlyCopy.__init__"},
        "cross_encoder_enabled": {"nous/x.py::cached_copy"},
        "mmr_enabled": {"nous/x.py::not_or"},
    }  # shared_reader's rrf_k is the shared object, read at each call
    assert found.dynamic == ["nous/x.py::unknown:16"]
    # an unallowlisted dynamic site refuses every key: it may reach any of them
    _inject(monkeypatch, Setting("a2ui_compose_max_per_hour"))
    assert "dynamic getattr/setattr" in _gate(found, set())["a2ui_compose_max_per_hour"][0]
