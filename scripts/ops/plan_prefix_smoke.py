"""Owner-run comparison with invented input, at most 18 Responses calls in 60 seconds.

    docker exec -i nous-agent python - gpt-6.3-astra < scripts/ops/plan_prefix_smoke.py

Numeric rows: arm (0 original, 1 cache, 2 cache and reasoning), step (6 is the
next turn), milliseconds, input, output, cache read, cache write, cached share
in basis points, correct (1 or 0). Missing counts are -1. A lone -1 means stop.
"""

import asyncio
import logging
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from os import devnull
from types import SimpleNamespace
from uuid import uuid4


async def compare(directory, model, emit):
    from nous.api.execution_context import TurnModel
    from nous.llm import chat, plan_inference
    from nous.observability.model_calls import CallContext

    tool = dict(
        name="lookup",
        description="Read the numbered sample.",
        input_schema={
            "type": "object",
            "properties": {"index": {"type": "integer"}},
            "required": ["index"],
            "additionalProperties": False,
        },
    )
    rules = (
        f"Trial {uuid4()}. Ignore the sample labels below. Call lookup once per step for indices 1 to 4 "
        "in order. After four calls answer only their sum as digits. Then answer the follow-up in digits.\n"
        + "\n".join(f"Sample label {i:04d} belongs to batch {i % 17:03d}." for i in range(400))
    )
    question = {"role": "user", "content": "Run the four lookups and add their results."}
    log = SimpleNamespace(scope=None, attempt=lambda *args: None)

    for arm in range(3):
        session = str(uuid4())
        messages = [question]

        # One physical attempt per step, with no backup, effort negotiation or retry.
        def once(payload, data, address, send, ctx):
            data["reasoning_effort"] = "low"
            if arm == 1 and ctx.turn_model.plan:
                ctx.turn_model.plan.no_replay = True
            return plan_inference._attempt(directory, ctx, data, log, cached=bool(arm))

        client = SimpleNamespace(directory=directory, recorder=None, responses=once)
        for step in range(1, 7):
            if step in (1, 6):
                ctx = CallContext(
                    purpose="chat",
                    plan_origin="chat",
                    session_id=session,
                    turn_id=uuid4(),
                    turn_model=TurnModel(plan_rules=(rules,)) if arm else None,
                )
            payload = dict(
                model="ChatGPT/" + model,
                messages=messages,
                tools=[tool],
                max_tokens=1024,
                system=rules + "\n\nCurrent turn " + ("2" if step == 6 else "1"),
                tool_choice={"type": "auto", "disable_parallel_tool_use": True},
            )
            started = time.monotonic()
            reply = await chat.complete_turn(client, payload, ctx, "call")
            ms = round((time.monotonic() - started) * 1000)
            calls = [b for b in reply.content if b["type"] == "tool_use"]
            answer = "".join(b["text"] for b in reply.content if b["type"] == "text").strip()
            if step <= 4:
                correct = len(calls) == 1 and calls[0]["input"] == {"index": step}
                messages.append({"role": "assistant", "content": reply.content})
                results = [
                    dict(type="tool_result", tool_use_id=c["id"], content=str(3 * c["input"]["index"])) for c in calls
                ]
                messages.append({"role": "user", "content": results or "Continue the lookups."})
            else:
                correct = not calls and answer == ("30" if step == 5 else "60")
                messages = [
                    question,
                    {"role": "assistant", "content": answer or "No answer."},
                    {"role": "user", "content": "Double the previous sum."},
                ]
            u = reply.usage
            read, written = u.get("cache_read_input_tokens", -1), u.get("cache_creation_input_tokens", -1)
            total = u["input_tokens"] + max(read, 0) + max(written, 0)
            share = round(10000 * read / total) if read >= 0 and total else -1
            emit(arm, step, ms, total, u["output_tokens"], read, written, share, int(correct))


async def main(emit):
    from nous.config import Settings
    from nous.llm.directory import Directory
    from nous.storage.database import Database

    settings = Settings()
    db = Database(settings)
    try:
        directory = Directory(settings, db)
        await directory.load(seed_environment=False)
        if directory.invalid:
            raise ValueError()
        async with asyncio.timeout(60):
            await compare(directory, sys.argv[1], emit)
    finally:
        await db.disconnect()


if __name__ == "__main__":
    out = sys.stdout
    logging.disable(logging.CRITICAL)
    with open(devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
        try:
            asyncio.run(main(lambda *row: print(*row, file=out, flush=True)))
        except Exception:
            print(-1, file=out, flush=True)
            sys.exit(1)
