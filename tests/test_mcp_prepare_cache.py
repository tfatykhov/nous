"""The manager checks an unchanged stored tool once, however often it plans."""

from types import SimpleNamespace

import pytest
from test_mcp_client_manager import OBJ, FakeRegistry, _server, _settings, _tool

from nous.api.tools import ToolDispatcher
from nous.mcp_client import bridge
from nous.mcp_client.manager import McpClientManager


@pytest.fixture
def manager():
    return McpClientManager(ToolDispatcher(), FakeRegistry([]), _settings())


@pytest.fixture
def checks(monkeypatch):
    seen = []
    real = bridge.input_schema_ok
    monkeypatch.setattr(bridge, "input_schema_ok", lambda schema: seen.append(1) or real(schema))
    return seen


def test_a_plan_checks_only_what_changed(manager, checks):
    rows = [_server("cal", "cal.example", _tool("cal", "list"), _tool("cal", "add"))]
    first = manager.plan(rows)
    assert len(checks) == 2
    denied = [_server("cal", "cal.example", _tool("cal", "list", "deny"), _tool("cal", "add"))]
    again = manager.plan(denied)
    assert len(checks) == 2 and [t.prepared for t in again[0].tools] == [t.prepared for t in first[0].tools]
    assert {t.tool: t.reason is None for t in again[0].tools} == {"list": False, "add": True}
    other = {"type": "object", "properties": {"day": {"type": "integer"}}}
    changed = manager.plan([_server("cal", "cal.example", _tool("cal", "list", schema=other), _tool("cal", "add"))])
    assert len(checks) == 3
    assert next(t for t in changed[0].tools if t.tool == "list").prepared.schema["properties"] == other["properties"]


def test_only_accepted_stored_tools_are_kept(manager, checks):
    manager._prepare("s", "probed", "Bearer secret", OBJ, remember=False)
    assert manager._prepare("s", "bad", "", {"type": "object", "properties": {"_x": {}}}).schema is None
    assert manager._prepare("s", "bad", "", {"a": object()}).schema is None
    assert manager._prepared == {}
    kept = manager._prepare("s", "ok", "", OBJ)
    assert manager._prepare("s", "ok", "", dict(OBJ), remember=False) is kept
    manager._settings = SimpleNamespace(mcp_client_schema_max_chars=5)
    assert manager._prepare("s", "ok", "", OBJ).schema is None
