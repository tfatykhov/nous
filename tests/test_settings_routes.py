"""Settings to UI, Phase 1a: ``/autonomy/settings`` (real Postgres for the store): the owner guard, the rows, a save and
a reset with ``expected``, the sentences of a refusal (never a value of another field), undo and the log kind."""

from __future__ import annotations

import hashlib
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete

from nous.autonomy import registry
from nous.autonomy import store as store_module
from nous.autonomy.registry import Setting
from nous.autonomy.store import AutonomyStore
from nous.config import Settings
from nous.storage.models import AutonomySetting, AutonomySettingLog, ToolGuardRow
from tests.test_autonomy_routes import OWNER, OWNER_VALUE, _app, _send, _settings
from tests.test_autonomy_store import _BrokenDatabase

pytestmark = pytest.mark.postgres_only

SECRET = "sk-test-SECRET-do-not-echo-4242"


@pytest.fixture
def agent_id() -> str:
    return f"test-settings-routes-{uuid.uuid4().hex[:12]}"


@pytest_asyncio.fixture
async def cleanup(db, agent_id: str):
    yield
    async with db.session() as session:
        for model in (AutonomySetting, AutonomySettingLog, ToolGuardRow):
            await session.execute(delete(model).where(model.agent_id == agent_id))
        await session.commit()


async def _setup(db, agent_id: str, **over):
    args = {
        "_env_file": None,
        "agent_id": agent_id,
        "owner_route_secret_sha256": hashlib.sha256(OWNER_VALUE.encode()).hexdigest(),
        "autonomy_settings_enabled": True,
        **over,
    }
    settings = Settings(**args)
    store = AutonomyStore(db, settings, make_candidate=lambda overrides: Settings(**{**args, **overrides}))
    await store.load()
    return settings, store, _app(db, settings, store)


def _row(body: dict, key: str) -> dict:
    return next(row for row in body["settings"] if row["key"] == key)


async def test_every_route_needs_the_owners_secret(db, agent_id, cleanup):
    _settings_, _store, app = await _setup(db, agent_id)
    for method, path, body in [
        ("GET", "/autonomy/settings", None),
        ("PUT", "/autonomy/settings/mmr_enabled", {"value": True, "expected": None}),
        ("DELETE", "/autonomy/settings/mmr_enabled", {"expected": None}),
    ]:
        response = await _send(app, method, path, json=body)
        assert response.status_code == 403, path


async def test_the_list_save_and_reset(db, agent_id, cleanup):
    settings, store, app = await _setup(db, agent_id, NOUS_SESSION_TIMEOUT=900)
    body = (await _send(app, "GET", "/autonomy/settings", headers=OWNER)).json()
    assert body["enabled"] and body["loaded"] and body["kill_switch"] is False
    assert [row["key"] for row in body["settings"]] == [s.key for s in registry.SETTINGS]
    row = _row(body, "session_idle_timeout")
    assert row["env"] == "NOUS_SESSION_TIMEOUT" and row["type"] == "int" and row["unit"] == "seconds"
    assert (row["value"], row["server_value"], row["default"], row["source"]) == (900, 900, 1800, "server")
    assert (row["low"], row["high"], row["last_change"]) == (60, 86400, None)
    assert _row(body, "mmr_enabled")["source"] == "default"

    put = await _send(
        app, "PUT", "/autonomy/settings/session_idle_timeout", headers=OWNER, json={"value": 300, "expected": None}
    )
    assert put.status_code == 200 and put.json()["changed"] is True
    saved = put.json()["setting"]
    assert (saved["value"], saved["source"], saved["last_change"]["actor"]) == (300, "here", "owner")
    assert settings.session_idle_timeout == 300

    stale = await _send(
        app, "PUT", "/autonomy/settings/session_idle_timeout", headers=OWNER, json={"value": 400, "expected": None}
    )
    assert stale.status_code == 409 and settings.session_idle_timeout == 300

    reset = await _send(
        app,
        "DELETE",
        "/autonomy/settings/session_idle_timeout",
        headers=OWNER,
        json={"expected": saved["last_change"]["id"]},
    )
    assert reset.status_code == 200 and reset.json()["setting"]["source"] == "server"
    assert settings.session_idle_timeout == 900

    log = (await _send(app, "GET", "/autonomy/log?kind=settings", headers=OWNER)).json()["changes"]
    label = "Idle time before a conversation ends"
    assert [(c["label"], c["new"]) for c in log] == [(label, None), (label, 300)]
    assert (await _send(app, "GET", "/autonomy/log?kind=limits", headers=OWNER)).json()["changes"] == []


async def test_undo_of_a_setting_through_the_route(db, agent_id, cleanup):
    settings, _store, app = await _setup(db, agent_id)
    await _send(app, "PUT", "/autonomy/settings/mmr_enabled", headers=OWNER, json={"value": True, "expected": None})
    change = (await _send(app, "GET", "/autonomy/log?kind=settings", headers=OWNER)).json()["changes"][0]
    undo = await _send(app, "POST", f"/autonomy/log/{change['id']}/undo", headers=OWNER, json={})
    assert undo.status_code == 200 and undo.json()["changed"] is True
    assert settings.mmr_enabled is False


@pytest.mark.parametrize(
    ("body", "words"),
    [
        ({"value": "yes", "expected": None}, "Spread out similar results must be on or off"),
        ({"value": 1, "expected": None}, "Spread out similar results must be on or off"),
        ({"value": True}, "Not accepted: expected."),  # expected is required
        ({"value": True, "expected": None, "actor": "x"}, "Not accepted: actor."),
    ],
)
async def test_a_bad_body_or_value_is_400_and_writes_nothing(db, agent_id, cleanup, body, words):
    settings, store, app = await _setup(db, agent_id)
    response = await _send(app, "PUT", "/autonomy/settings/mmr_enabled", headers=OWNER, json=body)
    assert response.status_code == 400 and words in response.json()["error"]
    assert settings.mmr_enabled is False and await store.changes(kind="settings") == []


async def test_a_400_from_the_candidate_names_no_secret(db, agent_id, cleanup, monkeypatch):
    monkeypatch.setattr(registry, "SETTINGS", (Setting("fact_format_max_chars", "Fact cap", "characters", 0, 1000),))
    _settings_, _store, app = await _setup(db, agent_id, ANTHROPIC_API_KEY=SECRET, DB_PASSWORD=SECRET)
    response = await _send(
        app, "PUT", "/autonomy/settings/fact_format_max_chars", headers=OWNER, json={"value": 10, "expected": None}
    )
    assert response.status_code == 400
    assert response.json()["error"].startswith("Fact cap:") and SECRET not in response.text


async def test_an_unknown_key_is_404(db, agent_id, cleanup):
    _settings_, _store, app = await _setup(db, agent_id)
    for key in ("max_turns", "db_password", "no_such"):
        response = await _send(
            app, "PUT", f"/autonomy/settings/{key}", headers=OWNER, json={"value": 1, "expected": None}
        )
        assert response.status_code == 404, key


async def test_the_kill_switch_is_shown_and_a_save_is_503(db, agent_id, cleanup):
    _settings_, _store, app = await _setup(db, agent_id, settings_overrides_ignored=True)
    assert (await _send(app, "GET", "/autonomy/settings", headers=OWNER)).json()["kill_switch"] is True
    response = await _send(
        app, "PUT", "/autonomy/settings/mmr_enabled", headers=OWNER, json={"value": True, "expected": None}
    )
    assert response.status_code == 503


async def test_with_the_store_off_or_not_loaded(agent_id, monkeypatch):
    monkeypatch.setattr(store_module, "RETRY_FIRST_SECONDS", 3600.0)
    off = _settings(agent_id, autonomy_settings_enabled=False, tool_guard_enabled=False)
    app = _app(None, off, None)
    assert (await _send(app, "GET", "/autonomy/settings", headers=OWNER)).json() == {"enabled": False}
    put = await _send(
        app, "PUT", "/autonomy/settings/mmr_enabled", headers=OWNER, json={"value": True, "expected": None}
    )
    assert put.status_code == 503

    settings = _settings(agent_id)
    store = AutonomyStore(_BrokenDatabase(), settings)
    await store.load()
    try:
        app = _app(None, settings, store)
        assert (await _send(app, "GET", "/autonomy/settings", headers=OWNER)).json()["loaded"] is False
        for method, body in (("PUT", {"value": True, "expected": None}), ("DELETE", {"expected": None})):
            response = await _send(app, method, "/autonomy/settings/mmr_enabled", headers=OWNER, json=body)
            assert response.status_code == 503, method
    finally:
        await store.close()
