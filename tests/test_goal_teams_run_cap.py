"""A team's run ends with its report: at its token cap, at its rounds and at its tool calls it makes one closing call
with the same tools, in which only the report runs. It stops before its next model call once its row was ended, and a
run that dies still says what it spent. Any other task's requests and ends are as before."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from f099_support import env_factory, make_child, runner_env, say, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import update
from team_support import team_session, team_world

from nous import team_task, worker_options
from nous.api.runner import CLOSING_REPORT_NOTE, REPORT_AS_JSON_NOTE, TEXT_END_NOTE
from nous.api.subtask_tools import build_submit_final_report_schema
from nous.handlers.subtask_executor import HardenedRunState, execute_hardened
from nous.handlers.subtask_worker import SubtaskWorkerPool
from nous.storage.models import Subtask

pytestmark = pytest.mark.postgres_only

SUMMARY = "The team plan costs 12 units per seat and month (https://example.com/prices), billed yearly."
REPORT = use("submit_final_report", summary=SUMMARY, confidence=0.8)
LOOK = use("list_tasks")
COST = 110  # tokens of one scripted model call
TOOLS = ("list_tasks",)
MODEL = "claude-x"


@pytest.fixture(autouse=True)
def _no_loader():
    yield
    team_task.set_task_loader(None)


def checked(row: Subtask, task: team_task.TeamTask) -> team_task.CheckedTask:
    """The record of a run whose row is what was checked."""
    record = team_task.CheckedTask(
        run_id=row.id,
        root_id=task.root_id,
        n=task.n,
        cap=task.cap,
        goal_title="g",
        goal_done_when="d",
        member="Researcher 1",
        title="t",
        brief="b",
        done_when="d",
        tools=TOOLS,
        role_id=None,
        role_version=None,
        model=MODEL,
        input_digests=(),
        text_hash="",
        task_text=row.task,
    )
    return replace(record, text_hash=team_task._hash_of(record, ()))


async def run_of(w, root, *, cap: int | None, **meta) -> Subtask:
    """A pending run under ``root`` with a tool list: a team's with the token cap ``cap``, an ordinary task for None."""
    child = await make_child(w.env, root)
    run_id = uuid.UUID(child.source_id)
    async with w.db.session() as s:
        row = await s.get(Subtask, run_id)
        team = {}
        if cap is not None:
            task = team_task.TeamTask(uuid.uuid4(), root.id, 1, cap)
            team = {**team_task.build_stamp(task), "max_attempts": 1}
            record = checked(row, task)
            team_task.set_task_loader(AsyncMock(return_value=record))
        row.model = MODEL
        row.metadata_ = {**row.metadata_, **worker_options.build_stamp(None, TOOLS), **team, **meta}
        row.status, row.worker_id = "running", "worker-0"
        await s.commit()
    return await w.env.heart.subtasks.get(run_id)


async def go(w, subtask, **kw):
    return await execute_hardened(
        subtask, f"subtask-{subtask.id.hex[:8]}", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings, **kw
    )


async def world(runner_env, *steps, **settings):  # noqa: F811
    w = await team_world(runner_env, *steps, **settings)
    _goal, root, _row = await team_session(w)
    return w, root


def note_in(call: dict) -> bool:
    return any(note == CLOSING_REPORT_NOTE for _at, note in call.get("tail_notes") or [])


def names(call: dict) -> list[str]:
    return [tool["name"] for tool in call["tools"]]


async def test_at_the_cap_the_run_is_asked_for_its_report_and_gives_it(runner_env):  # noqa: F811
    w, root = await world(runner_env, [LOOK], [LOOK], [REPORT])
    run = await run_of(w, root, cap=2 * COST)
    text, result = await go(w, run)
    assert result.ok and text == SUMMARY
    calls = w.model.calls
    assert len(calls) == 3 and [note_in(c) for c in calls] == [False, False, True]
    assert names(calls[2]) == names(calls[0]) == names(calls[1])
    row = await w.env.heart.subtasks.get(run.id)
    assert (row.status, row.final_outcome, row.attempts) == ("completed", "completed", 1)
    assert row.tokens_in + row.tokens_out == 3 * COST  # the overrun is that one call


async def test_cache_writes_count_toward_the_cap_and_cache_reads_do_not(runner_env):  # noqa: F811
    w, root = await world(runner_env, [LOOK], [LOOK], [REPORT])
    w.model.usage = {"input_tokens": 100, "output_tokens": 10, "cache_creation_input_tokens": 1000,
                     "cache_read_input_tokens": 50_000}
    run = await run_of(w, root, cap=1500)
    text, result = await go(w, run)
    assert result.ok and text == SUMMARY
    assert [note_in(c) for c in w.model.calls] == [False, False, True]  # the second call's writes reach the cap
    row = await w.env.heart.subtasks.get(run.id)
    assert (row.tokens_in, row.tokens_out) == (3 * 1100, 3 * 10)  # uncached input plus writes, never reads


async def test_a_members_own_partial_report_at_the_cap_can_be_resumed(runner_env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(team_task, "task_files", lambda *_: ["notes.md"])
    call = use("submit_final_report", status="partial", summary=SUMMARY, unchecked="Archive installation.")
    w, root = await world(runner_env, [LOOK], [call])
    run = await run_of(w, root, cap=COST)
    text, result = await go(w, run)
    saved = await w.env.heart.subtasks.get(run.id)
    assert result.reason == team_task.PARTIAL_CAP and text == SUMMARY
    assert saved.metadata_["partial_cap"] and not saved.metadata_.get("synthesized")
    assert saved.report_jsonb["stopped_by"] == "tokens"
    assert saved.report_jsonb["unchecked"] == "Archive installation."
    assert saved.report_jsonb["files"] == ["notes.md"] and saved.report_jsonb["cap"] == COST


async def test_below_the_cap_the_run_is_asked_for_nothing(runner_env):  # noqa: F811
    w, root = await world(runner_env, [LOOK], [REPORT])
    run = await run_of(w, root, cap=2 * COST)
    _text, result = await go(w, run)
    assert result.ok and not any(note_in(c) for c in w.model.calls)


async def test_in_the_closing_call_only_the_report_runs(runner_env, monkeypatch):  # noqa: F811
    w, root = await world(runner_env, [LOOK], [LOOK, REPORT, LOOK])
    ran = []
    real = w.env.dispatcher.dispatch

    async def dispatch(name, *args, **kwargs):
        ran.append(name)
        return await real(name, *args, **kwargs)

    monkeypatch.setattr(w.env.dispatcher, "dispatch", dispatch)
    _text, result = await go(w, await run_of(w, root, cap=COST))
    assert result.ok and ran == ["list_tasks"]  # the one of the first call


async def test_in_the_closing_call_no_other_tool_of_the_runs_own_runs(runner_env):  # noqa: F811
    w, root = await world(runner_env, [LOOK], [use("another", x=1), REPORT])
    ran, real = [], w.env.runner.run_turn

    async def another(**kw):
        ran.append(kw)
        return "done", False

    async def run_turn(**kw):
        schema = {"name": "another", "description": "d", "input_schema": {"type": "object", "properties": {}}}
        return await real(**{**kw, "extra_tools": {**kw["extra_tools"], "another": (schema, another)}})

    w.env.runner.run_turn = run_turn
    _text, result = await go(w, await run_of(w, root, cap=COST))
    assert result.ok and ran == []


@pytest.mark.parametrize("limit", ["tool_calls", "rounds"])
async def test_its_rounds_and_its_tool_calls_end_the_same_way(runner_env, limit):  # noqa: F811
    over = {"subtask_tool_call_limit": 2} if limit == "tool_calls" else {"max_turns": 2}
    w, root = await world(runner_env, [LOOK], [LOOK], [REPORT], **over)
    _text, result = await go(w, await run_of(w, root, cap=1_000_000))
    assert result.ok and [note_in(c) for c in w.model.calls] == [False, False, True]
    assert {"tool_choice", "skip_thinking"}.isdisjoint(w.model.calls[-1])


@pytest.mark.parametrize("limit", ["calls", "rounds"])
async def test_partial_report_records_the_limit(runner_env, limit):  # noqa: F811
    over = {"subtask_tool_call_limit": 2} if limit == "calls" else {"max_turns": 2}
    report = use("submit_final_report", status="partial", summary=SUMMARY, unchecked="Long tests")
    w, root = await world(runner_env, [LOOK], [LOOK], [report], **over)
    run = await run_of(w, root, cap=1_000_000)
    await go(w, run)
    saved = await w.env.heart.subtasks.get(run.id)
    assert saved.report_jsonb["stopped_by"] == limit


@pytest.mark.parametrize("limit", ["tool_calls", "rounds"])
async def test_another_task_ends_without_tools_as_before(runner_env, limit):  # noqa: F811
    over = {"subtask_tool_call_limit": 2} if limit == "tool_calls" else {"max_turns": 2}
    w, root = await world(runner_env, [LOOK], [LOOK], [say("I ran out.")], subtask_max_attempts=1, **over)
    _text, result = await go(w, await run_of(w, root, cap=None))
    assert not result.ok and result.outcome == "incomplete_no_terminal"
    assert w.model.calls[-1]["tools"] is None and "tail_notes" not in w.model.calls[-1]


async def test_the_requests_of_another_task_are_as_before(runner_env):  # noqa: F811
    """The same steps as a run that stays below its cap: the same requests, and the loop is handed nothing new."""
    seen = []
    for cap in (None, 1_000_000):
        w, root = await world(runner_env, [LOOK], [REPORT])
        kwargs = {}
        real = w.env.runner.run_turn

        async def run_turn(**kw):
            kwargs.update(kw)
            return await real(**kw)

        w.env.runner.run_turn = run_turn
        await go(w, await run_of(w, root, cap=cap))
        seen.append((set(kwargs), [sorted(c) for c in w.model.calls], [names(c) for c in w.model.calls]))
    plain, team = seen
    assert plain[1:] == team[1:]
    assert team[0] - plain[0] == {"token_cap", "stop_check", "usage_out", "extend_cap", "cap_evidence"}


async def test_a_closing_call_with_no_report_keeps_partial_work_once(runner_env):  # noqa: F811
    w, root = await world(runner_env, [LOOK], [say("Here is what I found.")])
    run = await run_of(w, root, cap=COST)
    _text, result = await go(w, run)
    row = await w.env.heart.subtasks.get(run.id)
    assert result.outcome == row.final_outcome == "incomplete_blocked"
    assert row.status == "completed" and row.attempts == 1
    assert row.metadata_["partial_cap"] is row.metadata_["synthesized"] is True
    assert row.metadata_["team"] == run.metadata_["team"]
    assert row.report_jsonb["synthesized"] and "Here is what I found." in row.result
    assert row.report_jsonb["tokens"] == 2 * COST and row.report_jsonb["cap"] == COST
    assert {"tool_choice", "skip_thinking"}.isdisjoint(w.model.calls[-1])
    assert len(w.model.calls) == 2


def nudges(call: dict) -> int:
    return sum(m["role"] == "user" and m["content"] == TEXT_END_NOTE for m in call["messages"])


async def test_a_run_that_ends_with_words_is_told_once_to_send_its_report_and_sends_it(runner_env):  # noqa: F811
    w, root = await world(runner_env, [LOOK], [say("Here is what I found.")], [REPORT])
    run = await run_of(w, root, cap=1_000_000)
    text, result = await go(w, run)
    assert result.ok and text == SUMMARY
    calls = w.model.calls
    assert [nudges(c) for c in calls] == [0, 0, 1] and calls[2]["messages"][-1]["content"] == TEXT_END_NOTE
    assert calls[2]["messages"][-2] == {"role": "assistant", "content": [say("Here is what I found.")]}
    assert names(calls[2]) == names(calls[0])  # the same tools: it may read on
    row = await w.env.heart.subtasks.get(run.id)
    assert (row.status, row.attempts, row.tokens_in + row.tokens_out) == ("completed", 1, 3 * COST)


WORDS = [LOOK], [say("Here is what I found.")], [say("As I said.")]


async def test_a_run_that_ends_with_words_again_is_asked_for_its_report_as_json_and_it_runs(runner_env):  # noqa: F811
    w, root = await world(runner_env, *WORDS, [say(json.dumps({"summary": SUMMARY, "confidence": 0.8}))])
    run = await run_of(w, root, cap=1_000_000)
    text, result = await go(w, run)
    assert result.ok and text == SUMMARY
    calls = w.model.calls
    assert [c.get("tool_choice") for c in calls] == [None, None, None, {"type": "none"}]
    assert [c.get("output_format") for c in calls[:3]] == [None] * 3
    schema = calls[3]["output_format"]["schema"]
    assert calls[3]["output_format"]["type"] == "json_schema" and schema["additionalProperties"] is False
    assert "minLength" not in schema["properties"]["summary"] and "minimum" not in schema["properties"]["confidence"]
    assert "default" not in schema["properties"]["findings"] and schema["required"] == ["summary"]
    assert names(calls[3]) == names(calls[0])  # the same tools: the cached prefix holds
    assert [nudges(c) for c in calls] == [0, 0, 1, 1] and calls[3]["messages"][-1]["content"] == REPORT_AS_JSON_NOTE
    row = await w.env.heart.subtasks.get(run.id)
    assert (row.status, row.attempts, row.tokens_in + row.tokens_out) == ("completed", 1, 4 * COST)


@pytest.mark.parametrize(
    ("words", "outcome"),
    [
        (json.dumps({"summary": "Done."}), "validation_failed"),  # a report the run's checks refuse
        (json.dumps([{"summary": SUMMARY}]), "incomplete_no_terminal"),  # JSON, but not an object
    ],
)
async def test_a_report_as_json_that_cannot_be_taken_fails_as_before(runner_env, words, outcome):  # noqa: F811
    w, root = await world(runner_env, *WORDS, [say(words)])
    run = await run_of(w, root, cap=1_000_000)
    _text, result = await go(w, run)
    row = await w.env.heart.subtasks.get(run.id)
    assert result.outcome == outcome and (row.status, row.attempts) == ("failed", 1) and len(w.model.calls) == 4


@pytest.mark.parametrize(
    ("limit", "calls"),
    [({"max_turns": 3}, 3), ({"cap": 3 * COST}, 3), ({"max_turns": 2}, 2), ({"cap": 2 * COST}, 2)],
)
async def test_words_at_the_token_cap_get_a_closing_call_but_not_at_the_round_limit(runner_env, limit, calls):  # noqa: F811
    """The cap still gets a closing call when the worker ends its turn in words."""
    w, root = await world(runner_env, *WORDS[:calls], [REPORT], **{k: v for k, v in limit.items() if k != "cap"})
    _text, result = await go(w, await run_of(w, root, cap=limit.get("cap", 1_000_000)))
    if "cap" in limit:
        assert len(w.model.calls) == calls + 1 and note_in(w.model.calls[-1])
        assert result.ok and _text == SUMMARY
    else:
        assert result.outcome == "incomplete_blocked"
        assert _text == WORDS[calls - 1][0]["text"] and len(w.model.calls) == calls
    assert not any("output_format" in c for c in w.model.calls)


async def test_plain_final_answer_keeps_the_text_as_partial_work(runner_env):  # noqa: F811
    w, root = await world(runner_env, *WORDS, [say(SUMMARY)])
    run = await run_of(w, root, cap=1_000_000)
    text, result = await go(w, run)
    assert result.outcome == "incomplete_blocked" and text == SUMMARY
    assert (await w.env.heart.subtasks.get(run.id)).report_jsonb["status"] == "partial"


@pytest.mark.parametrize("status", ["done", "partial", "question"])
async def test_handoff_reaches_the_lead(runner_env, status):  # noqa: F811
    from nous.heart.result_inbox import subtask_envelope

    call = use("submit_final_report", status=status, summary=SUMMARY, findings=["two packages"], files="out/list",
               unchecked="installation", questions="Which release?", handoff="Use the signed package")
    w, root = await world(runner_env, [call])
    run = await run_of(w, root, cap=1_000_000)
    text, result = await go(w, run)
    assert result.ok == (status == "done") and text == SUMMARY
    row = await w.env.heart.subtasks.get(run.id)
    envelope = subtask_envelope(row, 1500)
    assert envelope.msg_type == ("INFORM" if result.ok else "BLOCKED")
    assert row.report_jsonb["status"] == status
    assert all(v in envelope.body for v in ("Which release?", "installation", "out/list", "two packages", "signed"))
    assert "status" not in build_submit_final_report_schema(False)["input_schema"]["properties"]


class Refused(Exception):
    status_code = 400  # as the SDK's error says it, under the client's own RuntimeError


def refused() -> RuntimeError:
    error = RuntimeError("Anthropic SDK error: output_config.format")
    error.__cause__ = Refused()
    return error


async def test_a_report_as_json_the_api_refuses_ends_the_run_as_before(runner_env):  # noqa: F811
    w, root = await world(runner_env, *WORDS, refused())
    run = await run_of(w, root, cap=1_000_000)
    _text, result = await go(w, run)
    assert result.outcome == "incomplete_no_terminal" and len(w.model.calls) == 4


async def test_any_other_failure_of_the_json_request_is_a_failure_as_before(runner_env):  # noqa: F811
    w, root = await world(runner_env, *WORDS, RuntimeError("API request timed out: read"))
    run = await run_of(w, root, cap=1_000_000)
    _text, result = await go(w, run)
    assert result.outcome == "errored" and "timed out" in result.reason and len(w.model.calls) == 4


THINKING = {"type": "thinking", "thinking": "", "signature": "sig-1"}


@pytest.mark.parametrize("reply", [[THINKING], [THINKING, say("  ")], []])
async def test_a_reply_with_no_words_is_not_nudged(runner_env, reply):  # noqa: F811
    w, root = await world(runner_env, [LOOK], reply)
    _text, result = await go(w, await run_of(w, root, cap=1_000_000))
    assert result.outcome == "incomplete_no_terminal" and len(w.model.calls) == 2


async def test_the_nudge_carries_the_replys_thinking_unchanged(runner_env):  # noqa: F811
    first = [THINKING, say("Here is what I found.")]
    w, root = await world(runner_env, [LOOK], first, [REPORT])
    text, result = await go(w, await run_of(w, root, cap=1_000_000))
    assert result.ok and text == SUMMARY
    assert w.model.calls[2]["messages"][-2:] == [
        {"role": "assistant", "content": first},
        {"role": "user", "content": TEXT_END_NOTE},
    ]


async def test_a_run_whose_report_carries_a_payload_is_nudged_but_not_asked_for_json(runner_env):  # noqa: F811
    """The F062 payload property (any type) cannot be put as a format: one nudge, then the run ends as before. (A team
    task refuses a payload schema at its run check, so the runner is driven directly.)"""
    w, _root = await world(runner_env, [say("Here is what I found.")], [say("As I said.")])

    async def done(**_kw):
        return "ok", False

    report = build_submit_final_report_schema(True)
    said, *_ = await w.env.runner.run_turn(
        "s-payload",
        "go",
        is_background=True,
        skip_episode=True,
        token_cap=10**9,
        extra_tools={"submit_final_report": (report, done)},
    )
    assert said == "As I said." and len(w.model.calls) == 2 and [nudges(c) for c in w.model.calls] == [0, 1]
    assert not any("output_format" in c or "tool_choice" in c for c in w.model.calls)


async def test_another_task_that_ends_with_words_is_told_nothing(runner_env):  # noqa: F811
    w, root = await world(runner_env, [LOOK], [say("Here is what I found.")], subtask_max_attempts=1)
    _text, result = await go(w, await run_of(w, root, cap=None))
    assert result.outcome == "incomplete_no_terminal" and len(w.model.calls) == 2
    assert not any(nudges(c) or "tool_choice" in c or "output_format" in c for c in w.model.calls)


@pytest.mark.parametrize("stamp", [5, {}, {"cap": "a lot"}, {"cap": True}, {"cap": -1}])
async def test_a_stamp_whose_cap_cannot_be_read_gets_no_call(runner_env, stamp):  # noqa: F811
    w, root = await world(runner_env)
    run = await run_of(w, root, cap=None, team=stamp, max_attempts=1)
    _text, result = await go(w, run)
    assert not result.ok and w.model.calls == []


async def _end(w, run, status: str) -> None:
    async with w.db.session() as s:
        await s.execute(update(Subtask).where(Subtask.id == run.id).values(status=status, final_outcome=status))
        await s.commit()


@pytest.mark.parametrize("status", ["cancelled", "failed", "completed"])
async def test_a_run_ended_meanwhile_makes_no_other_model_call(runner_env, status):  # noqa: F811
    w, root = await world(runner_env)
    run = await run_of(w, root, cap=1_000_000)

    async def ended_meanwhile(kwargs):
        await _end(w, run, status)
        return [LOOK]

    w.model._steps = [ended_meanwhile]
    await go(w, run)
    row = await w.env.heart.subtasks.get(run.id)
    assert len(w.model.calls) == 1 and row.status == status
    if status == "cancelled":
        assert row.tokens_in + row.tokens_out == COST and row.attempts == 1  # its usage is known


@pytest.mark.parametrize(
    ("settings", "cap"), [({}, COST), ({"subtask_tool_call_limit": 1}, 1_000_000), ({"max_turns": 1}, 1_000_000)]
)
async def test_a_run_ended_meanwhile_makes_no_closing_call_either(runner_env, settings, cap):  # noqa: F811
    w, root = await world(runner_env, **settings)
    run = await run_of(w, root, cap=cap)

    async def cancelled_meanwhile(kwargs):
        assert await w.env.heart.subtasks.cancel(run.id)
        return [LOOK]

    w.model._steps = [cancelled_meanwhile]
    await go(w, run)
    assert len(w.model.calls) == 1 and (await w.env.heart.subtasks.get(run.id)).status == "cancelled"


@pytest.mark.parametrize("broken", [True, False])
async def test_in_the_closing_call_a_report_that_cannot_be_read_does_not_run(runner_env, broken):  # noqa: F811
    w, root = await world(runner_env)
    real, n = w.env.runner._call_api, []
    w.model._steps = [[LOOK], [REPORT]]

    async def call(*args, **kwargs):
        response = await real(*args, **kwargs)
        n.append(1)
        if len(n) == 2 and broken:
            response.input_errors = {REPORT["id"]: "not JSON"}
        return response

    w.env.runner._call_api = call
    run = await run_of(w, root, cap=COST)
    _text, result = await go(w, run)
    assert len(n) == 2 and result.ok is not broken


async def test_in_the_closing_call_a_refused_report_does_not_run_and_only_the_first_accepted_one_does(
    runner_env,  # noqa: F811
    monkeypatch,
):
    second = use("submit_final_report", summary="Another summary, of the second call. " * 3, confidence=0.1)
    w, root = await world(runner_env, [LOOK], [REPORT, second])
    text, result = await go(w, await run_of(w, root, cap=COST))
    assert result.ok and text == SUMMARY

    w, root = await world(runner_env, [LOOK], [REPORT])
    real = w.env.runner._receive

    def receive(name, tool_input):
        got = real(name, tool_input)
        return replace(got, refusal="no") if name == "submit_final_report" else got

    monkeypatch.setattr(w.env.runner, "_receive", receive)
    _text, result = await go(w, await run_of(w, root, cap=COST))
    assert not result.ok


async def test_another_task_ended_meanwhile_goes_on_as_before(runner_env):  # noqa: F811
    w, root = await world(runner_env)
    run = await run_of(w, root, cap=None)

    async def cancelled_meanwhile(kwargs):
        await w.env.heart.subtasks.cancel(run.id)
        return [LOOK]

    w.model._steps = [cancelled_meanwhile, [REPORT]]
    await go(w, run)
    assert len(w.model.calls) == 2


async def test_a_row_that_cannot_be_read_does_not_stop_the_run(runner_env, monkeypatch):  # noqa: F811
    w, root = await world(runner_env, [LOOK], [REPORT])
    run = await run_of(w, root, cap=1_000_000)

    async def broken(_id):
        raise RuntimeError("no database")

    monkeypatch.setattr(w.env.heart.subtasks, "get", broken)
    _text, result = await go(w, run)
    assert result.ok


async def test_a_run_that_raises_says_what_its_calls_cost(runner_env):  # noqa: F811
    w, root = await world(runner_env, [LOOK], RuntimeError("the service failed"))
    run = await run_of(w, root, cap=1_000_000)
    await go(w, run)
    row = await w.env.heart.subtasks.get(run.id)
    assert row.status == "failed" and (row.tokens_in, row.tokens_out, row.tool_calls_made) == (100, 10, 1)


async def test_the_worker_keeps_partial_work_and_reports_it(runner_env):  # noqa: F811
    w, root = await world(runner_env, [LOOK], [say("Ready to resume.")])
    run = await run_of(w, root, cap=COST)
    pool = SubtaskWorkerPool(runner=w.env.runner, heart=w.env.heart, settings=w.env.settings)
    pool._notify_telegram = AsyncMock()
    pool._emit_event = AsyncMock()
    await pool._process_subtask(run)
    row = await w.env.heart.subtasks.get(run.id)
    assert row.final_outcome == "incomplete_blocked" and "Ready to resume." in row.result
    pool._emit_event.assert_awaited_once_with("subtask_completed", run, result=row.result)
    pool._notify_telegram.assert_awaited_once_with(run, result=row.result)


async def test_a_run_that_runs_out_of_time_says_what_its_calls_cost(runner_env):  # noqa: F811
    w, root = await world(runner_env)

    async def hangs(kwargs):
        await asyncio.sleep(30)

    w.model._steps = [[LOOK], hangs]
    run = await run_of(w, root, cap=1_000_000)
    run.timeout_seconds = 1
    pool = SubtaskWorkerPool(runner=w.env.runner, heart=w.env.heart, settings=w.env.settings)
    await pool._process_subtask(run)
    row = await w.env.heart.subtasks.get(run.id)
    assert (row.status, row.final_outcome) == ("failed", "timed_out")
    assert (row.tokens_in, row.tokens_out, row.tool_calls_made) == (100, 10, 1)


async def test_a_cancelled_state_is_not_charged_for_another_task(runner_env):  # noqa: F811
    w, root = await world(runner_env, RuntimeError("the service failed"))
    state = HardenedRunState()
    await go(w, await run_of(w, root, cap=None), state=state)
    assert (state.tokens_in, state.tokens_out) == (0, 0)


def test_progress_requires_a_recent_success_and_no_repetition_or_error_streak():
    from nous.cognitive.schemas import ToolResult

    def command(n, error=None):
        return ToolResult(tool_name="box_run", arguments={"command": str(n)}, result="Exit code: 0", error=error)

    def guard(*calls):
        evidence = team_task.CapEvidence()
        evidence.collect(calls)
        return evidence.progressing()

    assert guard(command(1))
    assert not guard(*([command(1)] * 3))
    assert not guard(command(1), *(command(i, "refused") for i in range(5)))
    reads = [ToolResult(tool_name="read_file", arguments={"path": str(i)}) for i in range(15)]
    assert not guard(command(1), *reads)
    assert not guard(command(1), *reads[:13], command(1))
    assert not guard(command(1), *reads, command(1))
    assert guard(command(1), *reads, command(2))
    failures = [ToolResult(tool_name="box_run", arguments={"command": str(i)}, result="Exit code: 1") for i in range(5)]
    assert not guard(command(9), *failures)
    assert guard(*reads, ToolResult(tool_name="box_keep"))
    assert not guard(ToolResult(tool_name="box_run", result="Exit code: 1"))


async def test_closing_command_is_recorded_and_never_executed(runner_env):  # noqa: F811
    command = use("box_run", command="make test")
    w, root = await world(runner_env, [say("The build needs tests."), command], [command])
    run = await run_of(w, root, cap=COST)
    _, result = await go(w, run)
    row = await w.env.heart.subtasks.get(run.id)
    assert result.outcome == "incomplete_blocked" and "build needs tests" in row.result
    assert row.report_jsonb["calls"][-1] == {"tool": "box_run", "outcome": "error"}
    assert w.model.calls[-1]["system_prompt"] == w.model.calls[0]["system_prompt"]
    assert "80% of this task" in str(w.model.calls[-1]["tail_notes"])


async def test_correction_is_replayed_in_a_new_attempt(runner_env, monkeypatch):  # noqa: F811
    # The executor supports retries, but a real team assignment is pinned to a single attempt.
    monkeypatch.setattr(team_task, "run_block", AsyncMock(return_value=""))
    note = "Check the second package."
    w, root = await world(runner_env, [use("submit_final_report", summary="Done.")], [REPORT],
                          subtask_max_attempts=2)
    run = await run_of(w, root, cap=1_000_000, max_attempts=2, lead_corrections=[note])
    _, result = await go(w, run)
    assert result.ok and len(w.model.calls) == 2
    assert all(str(call["tail_notes"]).count(note) == 1 for call in w.model.calls)
