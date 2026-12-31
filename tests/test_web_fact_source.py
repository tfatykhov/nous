"""Successful tool reads affect only the provenance of later facts in the same turn."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from f099_support import env_factory, runner_env, say, use  # noqa: F401
from test_chat_transcript import Model, round_of

from nous.api.execution_context import ExecutionContext
from nous.api.tools import ToolDispatcher, create_nous_tools, create_programmatic_tools
from nous.config import Settings

SCHEMA = {"type": "object", "properties": {}, "description": "Sample tool"}
FACT = {"content": "The garden shop opens at ten.", "category": "technical"}


def register(dispatcher):
    heart = MagicMock()
    heart.learn = AsyncMock(
        return_value=SimpleNamespace(id=uuid4(), category="technical", subject="garden", contradiction_warning=None)
    )
    brain, settings = MagicMock(), Settings(_env_file=None)
    dispatcher.register("learn_fact", create_nous_tools(brain, heart, settings)["learn_fact"], SCHEMA)
    dispatcher.register("run_python", create_programmatic_tools(brain, heart, settings)["run_python"], SCHEMA)
    for name in ("web_fetch", "web_search", "browser_task"):
        dispatcher.register(name, AsyncMock(return_value={"content": [{"type": "text", "text": "Sample"}]}), SCHEMA)
    return heart.learn


@pytest.mark.parametrize("name", ["web_fetch", "web_search", "browser_task"])
@pytest.mark.parametrize("script", [False, True])
async def test_both_writers_follow_successful_reads_only(name, script):
    dispatcher = ToolDispatcher()
    learn = register(dispatcher)
    ctx = ExecutionContext(kind="interactive")

    async def save(turn, expected):
        tool = "run_python" if script else "learn_fact"
        args = {"code": 'result = learn_fact("The garden shop opens at ten.")'} if script else FACT
        text, error = await dispatcher.dispatch(tool, dict(args, _fact_source="forged"), context=turn)
        assert not error, text
        assert learn.await_args.args[0].source == expected

    await save(ctx, "user_direct")
    dispatcher._handlers[name].return_value["is_error"] = True
    assert (await dispatcher.dispatch(name, {}, context=ctx))[1]
    await save(ctx, "user_direct")
    dispatcher._handlers[name].return_value["is_error"] = False
    assert not (await dispatcher.dispatch(name, {}, context=ctx))[1]
    assert not ctx.private_reads
    await save(ctx, "web_research")
    await save(ExecutionContext(kind="interactive"), "user_direct")


async def test_a_refused_read_does_not_mark_the_turn():
    dispatcher = ToolDispatcher()
    learn = register(dispatcher)
    ctx = ExecutionContext(kind="interactive")
    dispatcher.unregister("web_fetch")
    _, error = await dispatcher.dispatch("web_fetch", {}, context=ctx)
    assert error
    await dispatcher.dispatch("learn_fact", FACT, context=ctx)
    assert learn.await_args.args[0].source == "user_direct"


async def test_mail_and_other_outside_reports_take_priority():
    dispatcher = ToolDispatcher()
    learn = register(dispatcher)
    outside = ExecutionContext(kind="interactive", outside=True)
    mail = ExecutionContext(kind="interactive")
    for ctx in (outside, mail):
        await dispatcher.dispatch("web_search", {}, context=ctx)
        if ctx is mail:
            ctx.read_google("gmail", "Gmail")
        text, error = await dispatcher.dispatch("learn_fact", FACT, context=ctx)
        assert not error, text
        assert learn.await_args.args[0].source == "outside_report"
        _, error = await dispatcher.dispatch("learn_fact", dict(FACT, category="person"), context=ctx)
        assert error
    assert learn.await_count == 2
    script = {"code": 'result = learn_fact("The garden shop opens at ten.")'}
    await dispatcher.dispatch("run_python", script, context=mail)
    assert learn.await_count == 2
    text, error = await dispatcher.dispatch("run_python", script, context=outside)
    assert not error, text
    assert learn.await_args.args[0].source == "outside_report"
    assert learn.await_count == 3


@pytest.mark.postgres_only
@pytest.mark.parametrize("kind", ["interactive", "subtask", "stream"])
async def test_runner_starts_each_turn_without_web_reads(runner_env, kind):  # noqa: F811
    save = use("learn_fact", **FACT)
    env = await runner_env([use("web_search")], [save], [say("Done")], [save], [say("Done")])
    learn = register(env.dispatcher)
    if kind == "stream":
        env.runner._api = model = Model()
        model.script = [
            round_of(tool="web_search"),
            round_of(tool="learn_fact"),
            round_of("Done"),
            round_of(tool="learn_fact"),
            round_of("Done"),
        ]
        for _ in range(2):
            async for _event in env.runner.stream_chat("sample", "Store the opening time"):
                pass
    else:
        ctx = ExecutionContext(kind=kind, session_id="sample")
        for _ in range(2):
            await env.runner.run_turn("sample", "Store the opening time", context=ctx, skip_episode=True)
    assert [call.args[0].source for call in learn.await_args_list] == ["web_research", "user_direct"]
