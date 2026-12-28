"""The deployment controls belong to the process, never to an owner command."""

from unittest.mock import AsyncMock

import pytest

from nous.api.tools import ToolDispatcher
from nous.config import Settings


def test_empty_list_preserves_registration_and_aliases(monkeypatch):
    monkeypatch.setenv("NOUS_TOOL_ALLOWLIST", "")
    settings = Settings(_env_file=None)
    assert not settings.tool_allowlist
    dispatcher = ToolDispatcher(allowlist=settings.tool_allowlist)
    dispatcher.register("example", AsyncMock(), {})
    dispatcher.register_alias("old", "example", dict, "")
    assert dispatcher.alias_for("old").target == "example"
    assert dispatcher.is_registered("example")
    assert dispatcher.filter_extras({"other": 1}) == {"other": 1}


def test_list_limits_tools_without_changing_background_settings(monkeypatch, caplog):
    monkeypatch.setenv("NOUS_TOOL_ALLOWLIST", " recall_deep, mcp__home__lamp ")
    settings = Settings(_env_file=None, heartbeat_enabled=True)
    assert settings.heartbeat_enabled
    dispatcher = ToolDispatcher(allowlist=settings.tool_allowlist)
    dispatcher.register("recall_deep", AsyncMock(), {})
    dispatcher.register_alias("old", "recall_deep", dict, "")
    assert not dispatcher.alias_for("old")
    dispatcher.validate_allowlist()
    assert "mcp__home__lamp" in caplog.text
    dispatcher.register("mcp__home__lamp", AsyncMock(), {})
    dispatcher.register("mcp__home__other", AsyncMock(), {})
    assert dispatcher.is_registered("mcp__home__lamp")
    assert not dispatcher.is_registered("mcp__home__other")
    with pytest.raises(ValueError, match="typo"):
        ToolDispatcher(allowlist=frozenset({"typo"})).validate_allowlist()


def test_allowlisted_chat_tools_only_exist_on_turns_that_supply_them():
    dispatcher = ToolDispatcher(allowlist=frozenset({"ask_with_card", "show_chart"}))
    dispatcher.validate_allowlist()
    assert not dispatcher.is_registered("show_chart")
    extras = {name: ({"name": name}, object()) for name in ("show_chart", "show_web_media", "bash")}
    extras["ask_with_card"] = ({"name": "bash"}, object())
    assert set(dispatcher.filter_extras(extras)) == {"show_chart"}
