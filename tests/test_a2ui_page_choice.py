"""Thirty first-tool choices. A paid run requires explicit opt-in. No tool call is executed."""

import os
from types import SimpleNamespace

import pytest

from nous.a2ui.page_publish import register_page_tool
from nous.a2ui.tools import register_a2ui_tools
from nous.api.tools import ToolDispatcher
from nous.config import Settings

QUESTIONS = [
    "Ask me whether I approve tomorrow's draft.",
    "Give me a yes or no choice about archiving the notes.",
    "Ask which of the three meeting times I prefer.",
    "Get approval before changing the schedule.",
    "Let me choose between a monthly report and a weekly one.",
    "Ask me to confirm the final design.",
    "Collect my choice of train or bus.",
    "Ask whether to publish the new report.",
    "Show a decision prompt about keeping the reminders.",
    "Ask which chart I would like to see next.",
]
SIMPLE = [
    "Show sales of 12, 15 and 18 in a table.",
    "Plot a simple line chart of counts 4, 3, 5, 7.",
    "Display a daily step total of 4500.",
    "Show a short list of scheduled tasks.",
    "Compare 50 to 75 as two bars.",
    "Make a scorecard for 3 finished and 2 pending jobs.",
    "Show a tiny trend line of 1, 1, 2, 3, 5.",
    "Make a two-column table of cities and temperatures.",
    "Show a simple progress indicator at 45 percent.",
    "Display the last three weekly totals of 120, 134 and 142.",
]
RICH = [
    "Make a freehand drawing canvas with an eraser.",
    "Build a pendulum simulation with a length slider.",
    "Animate a solar system with editable orbits.",
    "Draw an interactive vector floor plan I can rearrange.",
    "Create a locally playable physics demonstration of bouncing balls.",
    "Let me rotate a 3D wireframe cube using WebGL.",
    "Show a fractal explorer with arbitrary zoom.",
    "Build an interactive color mixing wheel with a free layout.",
    "Animate the motion of a wave on a string.",
    "Render a WebAssembly-powered maze simulation.",
]


def choices(settings):
    dispatcher = ToolDispatcher()
    service = SimpleNamespace(_settings=settings)
    register_a2ui_tools(dispatcher, service, composer=SimpleNamespace(_settings=settings))
    register_page_tool(dispatcher, service, None)
    return dispatcher.available_tools("task", owner_chat=True)


def test_requests_and_available_choices():
    assert len(QUESTIONS) == len(SIMPLE) == len(RICH) == 10
    assert len(set(QUESTIONS + SIMPLE + RICH)) == 30
    names = {t["name"] for t in choices(Settings(_env_file=None, a2ui_page_cards_enabled=True))}
    assert {"publish_page", "push_surface", "compose_surface"} <= names


@pytest.mark.live_llm
@pytest.mark.skipif(os.getenv("NOUS_RUN_PAID_PAGE_CHOICES") != "1", reason="requires approval for 30 paid calls")
async def test_paid_page_choices():
    from nous.api.anthropic_client import create_client

    settings = Settings().model_copy(update={"a2ui_page_cards_enabled": True})
    tools = choices(settings)
    client = create_client(settings)
    counts = []
    await client.start()
    try:
        for group in [QUESTIONS, SIMPLE, RICH]:
            selected = []
            for prompt in group:
                result = await client.call(
                    {
                        "model": settings.model,
                        "max_tokens": 512,
                        "tools": tools,
                        "system": "Choose a companion tool. Assume any local artifact is ready.",
                        "messages": [{"role": "user", "content": prompt}],
                        "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
                    }
                )
                selected.append(next(b["name"] for b in result.content if b["type"] == "tool_use"))
            counts.append(selected.count("publish_page"))
    finally:
        await client.close()
    assert counts[0] == 0 and counts[1] <= 1 and counts[2] >= 8, counts
