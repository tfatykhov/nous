"""What work without worker options looks like (F123), rendered for ``tests/test_worker_options_off.py``.

``render`` covers the worker's prompt, the offered tools of each kind of turn and what ``_authorize_tool_call`` answers
for every tool in every mode. The fixture was rendered from the commit before F123; everything used here exists there.
Regenerate it only in a PR that changes one of these on purpose:

    PYTHONPATH=.;tests uv run python tests/worker_options_baseline.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from f099_support import StubCognitive

from nous.api.execution_context import ExecutionContext
from nous.api.runner import AgentRunner
from nous.api.tool_classes import TOOL_CLASSES
from nous.api.tools import ToolDispatcher
from nous.config import Settings
from nous.handlers.subtask_executor import execute_hardened

SNAPSHOT = Path(__file__).parent / "fixtures" / "worker_options_off.json"
MODES = ("off", "warn", "enforce")
IDS = tuple(uuid.UUID(f"00000000-0000-0000-0000-00000000000{n}") for n in (1, 2, 3))
# Metadata of rows with no options: none, a workflow step's and a lineage's.
ROWS = {
    "plain": {},
    "workflow_step": {"dag_id": str(IDS[0]), "node_name": "n"},
    "lineage": {"intention": {"id": str(IDS[1]), "root_id": str(IDS[2]), "authority": "internal_only"}},
}
# Newer than the record: the per-turn tools of a team's coordinator, and the sandbox's and the members' own, which no
# turn of it is offered (tests/test_box_tools.py).
NAMES = [
    name
    for name in TOOL_CLASSES
    if name
    not in (
        "task_assign",
        "ask_nous",
        "team_status",
        "ready_for_review",
        "task_drop",
        "box_run",
        "box_keep",
        "read_goal_file",
        "read_skill",
        "read_email",  # only owner chat, the owner's scheduled runs and the dedicated mailbox check
        "show_chart",  # only an owner chat stream offers charts
        "show_web_media",
        "ask_with_card",
        "publish_page",  # F130, registered only when page cards are on
        "message_nous",  # only with a connected person
    )
]


def settings(**over) -> Settings:
    base = dict(_env_file=None, agent_id="worker-options-off", ANTHROPIC_API_KEY="test-key")
    return Settings(**{**base, "subtask_hardening_enabled": True, **over})


def options_on(cfg: Settings, *, models=("model-a", "model-b"), sets=None, personas=None) -> Settings:
    """The owner's settings of worker options, set as the store sets them."""
    cfg._worker_options_mode, cfg._worker_models = "on", tuple(models)
    if sets is not None:
        cfg._worker_tool_sets = sets
    cfg._worker_personas = dict(personas or {})
    return cfg


def row(meta: dict, **over) -> SimpleNamespace:
    base = dict(
        id=IDS[0],
        task="Compare two snow reports",
        frame_type="research",
        model=None,
        output_format=None,
        success_criteria=None,
        metadata_=meta,
        timeout_seconds=600,
    )
    return SimpleNamespace(**{**base, **over})


async def prompt(subtask, cfg) -> str:
    """The prompt prefix the hardened executor gives ``run_turn``."""
    seen: list[str] = []

    async def run_turn(**kwargs):
        seen.append(kwargs["system_prompt_prefix"])
        return "", None, {}

    heart = MagicMock()
    heart.subtasks.complete, heart.subtasks.fail = AsyncMock(), AsyncMock()
    await execute_hardened(subtask, "s", runner=SimpleNamespace(run_turn=run_turn), heart=heart, settings=cfg)
    assert len(set(seen)) == 1
    return seen[0]


def runner(**over) -> AgentRunner:
    built = AgentRunner(StubCognitive(), None, MagicMock(), settings(**over))
    dispatcher = ToolDispatcher()
    for name in NAMES:
        dispatcher.register(name, MagicMock(), {"type": "object", "properties": {}, "description": name})
    built.set_dispatcher(dispatcher)
    return built


def offered(built: AgentRunner, ctx: ExecutionContext) -> list[str]:
    tools = built._offered_tools(ctx, "task", is_subtask=True, tool_filter=None, refuse_active=False)
    return [tool["name"] for tool in tools]


def authorized(built: AgentRunner, ctx: ExecutionContext) -> dict[str, str | None]:
    """Per tool: the code of the refusal, or None."""
    names = frozenset(offered(built, ctx))
    answers: dict[str, str | None] = {}
    for tool in NAMES:
        refusal = built._authorize_tool_call(ctx, tool, names, "s", {})
        answers[tool] = None if refusal is None else refusal.code
    return answers


def render() -> str:
    out: dict = {"prompt": {}, "offered": {}, "authorized": {}}
    for name, meta in ROWS.items():
        ctx = ExecutionContext.for_subtask(row(meta), "subtask-00000000")
        out["prompt"][name] = asyncio.run(prompt(row(meta), settings()))
        out["offered"][name] = offered(runner(), ctx)
        for mode in MODES:
            built = runner(tool_offered_set_enforcement_mode=mode, tool_context_policy_mode=mode)
            out["authorized"][f"{name}:{mode}"] = authorized(built, ctx)
    return json.dumps(out, indent=1, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    SNAPSHOT.write_text(render(), encoding="utf-8", newline="\n")
    sys.stdout.write(f"wrote {SNAPSHOT}\n")
