"""Models come from the turn. Only graded predictions count toward model calibration."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from nous.api.dashboard_queries import get_calibration_data
from nous.api.execution_context import ExecutionContext
from nous.api.tools import ToolDispatcher, register_nous_tools
from nous.brain.calibration import CalibrationEngine
from nous.storage.models import Decision


@pytest.mark.postgres_only
async def test_model_groups_share_the_calibration_denominator(session):
    agent = "model-" + uuid4().hex
    for model, count, outcome, confidence in [
        (None, 19, "success", 0.7),
        (None, 1, "pending", 0.9),
        ("small", 19, "success", 0.9),
        ("small", 1, "failure", 0),
        ("small", 1, "superseded", 0.5),
        ("small", 1, "noise", 0.9),
        ("large", 10, "partial", 0.8),
        ("large", 10, "failure", 0.8),
    ]:
        session.add_all(
            Decision(
                agent_id=agent,
                model=model,
                description="Choose a date for a delivery",
                category="process",
                stakes="low",
                confidence=confidence,
                outcome=outcome,
            )
            for _ in range(count)
        )
    await session.flush()
    report = await CalibrationEngine().compute(session, agent)
    assert report.reviewed_decisions == 58
    assert report.model_stats == (await get_calibration_data(session, agent))["model_stats"]
    for group in ("small", "Not recorded"):
        assert report.model_stats[group] == {"count": 19, "accuracy": None, "brier_score": None}
    assert report.model_stats["large"] == {"count": 20, "accuracy": 0.5, "brier_score": pytest.approx(0.365)}


@pytest.mark.parametrize("path", ["stream", "default", "worker", "direct", "mcp"])
async def test_tool_records_selected_model_and_ignores_supplied_metadata(path):
    from test_tool_call_recording import _runner, _scripted_api, _scripted_stream

    runner, _ = _runner(model="chat-model")
    dispatcher = ToolDispatcher()
    brain = MagicMock()
    brain.record = AsyncMock(return_value=MagicMock(quality_score=0.8))
    register_nous_tools(dispatcher, brain, MagicMock(), runner._settings)
    runner.set_dispatcher(dispatcher)
    args = dict(
        description="Use a weekly delivery schedule",
        category="process",
        stakes="low",
        confidence=0.73,
        _turn_model="forged",
    )
    rounds = [[("tool-1", "record_decision", args)]]
    if path in ("direct", "mcp"):
        ctx = ExecutionContext(kind="mcp") if path == "mcp" else None
        await dispatcher.dispatch("record_decision", args, context=ctx)
    else:
        scripted, _ = _scripted_api(rounds)

        async def call(payload, **kwargs):
            response = await scripted(payload["system"], payload["messages"])
            if path == "default":
                runner._settings.model = "changed-after-first-request"
            return response

        runner._api = SimpleNamespace(
            supports_call_context=True,
            records_calls=False,
            call=call,
            call_streaming_aggregated=call,
            stream=_scripted_stream(rounds),
        )
        runner._api_shared = True
        runner._cognitive.post_turn = AsyncMock()
        try:
            if path == "worker":
                await runner.run_turn(
                    "worker",
                    "go",
                    is_subtask=True,
                    model_override="home/worker",
                    context=ExecutionContext(kind="subtask"),
                )
            elif path == "stream":
                async for _ in runner.stream_chat("s", "go"):
                    pass
            else:
                await runner.run_turn("s", "go")
        finally:
            await runner.close()
        turn = runner._cognitive.post_turn.await_args.args[2]
        assert (
            turn.model
            == {"default": "changed-after-first-request", "worker": "home/worker", "stream": "chat-model"}[path]
        )
    brain.record.assert_awaited_once()
    decision = brain.record.await_args.args[0]
    assert decision.model == {"worker": "home/worker", "stream": "chat-model", "default": "chat-model"}.get(path)
    assert decision.confidence == 0.73
