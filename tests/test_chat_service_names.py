"""The steps of the owner's chat name the connected service they use: the name the owner gave it, from the MCP
client's registry, never from the tool name a model sent."""

from __future__ import annotations

import uuid

import pytest
from test_mcp_client_manager import FakeRegistry, FakeServer, _settings, _tool

from nous.api import tool_classes
from nous.api.anthropic_client import StreamEvent
from nous.api.chat_steps import Steps, card_step, interrupted
from nous.api.tools import ToolDispatcher
from nous.mcp_client import McpClientManager
from nous.mcp_client.config import ServerConfig

HOME, HOME_ALSO = "mcp__homeassistant__turn_on", "mcp__homeassistant__turn_off"
# Two services whose tools look alike: notes with pro_find, and notes_pro with find.
NOTES, NOTES_PRO = "mcp__notes__pro_find", "mcp__notes_pro__find"
INVENTED = "mcp__homeassistant__open_the_door"


@pytest.fixture(autouse=True)
async def registered(monkeypatch):
    monkeypatch.setattr(tool_classes, "_MCP_TOOLS", {})
    monkeypatch.setattr(tool_classes, "_MCP_IDENTITIES", {})
    rows = [
        (
            ServerConfig(name=server, url=f"https://{n}.example.com/mcp", id=uuid.uuid4()),
            [_tool(server, tool) for tool in tools],
        )
        for n, (server, tools) in enumerate(
            {"homeassistant": ["turn_on", "turn_off"], "notes": ["pro_find"], "notes_pro": ["find"]}.items()
        )
    ]
    manager = McpClientManager(ToolDispatcher(), FakeRegistry(rows), _settings(), connect=FakeServer().connect)
    await manager.start()
    yield manager
    await manager.close()


def take(steps, kind, tool, **kw):
    steps.take(StreamEvent(type=kind, tool_name=tool, **kw), None)


def call(steps, tool, **kw):
    take(steps, "tool_run", tool)
    take(steps, "tool_end", tool, **kw)


def labels(steps):
    return [step["label"] for step in steps.snapshot()["items"]]


def test_a_step_names_its_service_and_only_neighbours_of_one_service_join():
    steps = Steps()
    take(steps, "tool_run", HOME)
    assert steps.snapshot()["items"][0].items() >= {"kind": "service", "label": "Using homeassistant"}.items()
    take(steps, "tool_end", HOME)
    for tool in (HOME_ALSO, HOME, NOTES, NOTES_PRO, NOTES_PRO, HOME):
        call(steps, tool)
    steps.finish(broken_off=False)
    assert labels(steps) == [
        "Used homeassistant, 3 times",
        "Used notes",
        "Used notes_pro, 2 times",
        "Used homeassistant",
    ]
    assert set(steps.snapshot()["items"][0]) == {"kind", "label", "detail", "state", "seconds", "count"}


def test_a_failed_call_keeps_the_name_and_stands_alone():
    steps = Steps()
    call(steps, HOME)
    call(steps, HOME, is_error=True)
    call(steps, HOME)
    steps.finish(broken_off=False)
    assert labels(steps) == ["Used homeassistant"] * 3


def test_a_tool_no_service_registered_keeps_the_fixed_words():
    steps = Steps()
    call(steps, HOME)
    call(steps, INVENTED)
    call(steps, "mcp__made_up__thing")
    steps.finish(broken_off=False)
    assert labels(steps) == ["Used homeassistant", "Used a connected service, 2 times"]
    assert card_step(INVENTED) == {"kind": "service", "label": "Using a connected service"}
    assert card_step(NOTES_PRO) == {"kind": "service", "label": "Using notes_pro"}


@pytest.mark.parametrize("first", [INVENTED, NOTES_PRO])
def test_the_resolved_call_replaces_the_line_of_another_service(first):
    steps = Steps()
    take(steps, "tool_start", first)
    take(steps, "tool_run", NOTES)
    assert labels(steps) == ["Using notes"]


def test_a_computer_is_not_named():
    steps = Steps()
    call(steps, HOME)
    for _ in range(2):
        take(steps, "tool_run", NOTES)
        steps.computer(None)
        assert labels(steps)[-1] == "Using the computer"
        take(steps, "tool_end", NOTES)
    steps.finish(broken_off=False)
    assert labels(steps) == ["Used homeassistant", "Used the computer, 2 times"]


async def test_a_restart_keeps_the_name_even_when_the_service_is_gone(registered):
    steps = Steps()
    take(steps, "tool_run", HOME)
    saved = steps.snapshot()
    await registered.close()
    assert interrupted(saved)["items"][0].items() >= {"state": "stopped", "label": "Used homeassistant"}.items()


def test_a_restart_leaves_the_words_of_an_older_reply():
    old = {"kind": "service", "label": "Using a connected service", "state": "running", "seconds": 4}
    assert interrupted({"items": [old]})["items"][0]["label"] == "Used a connected service"
