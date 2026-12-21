"""The review's roles work as members do (owner, 2026-12-17): a member's tools that neither read private things nor
reach out nor write, a sandbox member's rounds, calls and time, their tool results never pruned or compressed, and a
stop with a hold before their history overflows the model's context."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from f099_support import env_factory, runner_env, say, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select
from team_support import team_world
from test_goal_teams_assign import set_goal, tools
from test_team_review_runs import SOURCE, TOOLS, answer, cycle_now, ready, received, step, turns

from nous import team_task, worker_options
from nous.api.execution_context import ExecutionContext
from nous.api.tool_classes import BOX_TOOLS
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.config import Settings
from nous.goals import review_runs
from nous.goals.team_tools import side_of
from nous.goals.team_work import register_goal_file_tool, task_loader, tasks_of
from nous.handlers.subtask_executor import execute_hardened
from nous.storage.models import Goal, GoalReviewTurn, GoalSession, Subtask, TeamTask


def test_the_roles_get_a_members_tools_that_read_nothing_private_and_send_nothing_out():
    assert review_runs.TOOLS == TOOLS == worker_options.resolve_tools(list(TOOLS), {}, box=True)
    assert set(TOOLS) <= worker_options.TEAM_TOOLS and side_of(TOOLS) == "neither"
    assert BOX_TOOLS.isdisjoint(TOOLS)  # box_run can push and merge
    assert not {"write_file", "cache_retrieve"} & set(TOOLS)  # a shared private folder; no original is cached


@pytest.mark.postgres_only
async def test_a_review_run_gets_a_sandbox_members_rounds_and_calls(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    [turn] = await turns(w)
    async with w.db.session() as s:
        run = await s.get(Subtask, turn.run_id)
    assert run.timeout_seconds == team_task.BOX_SECONDS == 3600
    seen = []

    async def run_turn(**kwargs):
        seen.append((kwargs["max_tool_calls"], kwargs.get("max_rounds"), kwargs["context"].review))
        raise RuntimeError("the call is all this test needs")

    monkeypatch.setattr(w.env.runner, "run_turn", run_turn)
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        await execute_hardened(run, "subtask-review", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings)
    finally:
        team_task.set_task_loader(None)
    assert seen[0] == (team_task.BOX_CALLS, team_task.BOX_ROUNDS, True) == (80, 60, True)


def test_a_review_run_stops_before_its_next_call_would_not_leave_room_for_its_reply():
    window, reply = 200_000, 4_096
    room = window - reply - team_task.REVIEW_CONTEXT_MARGIN
    team_task.review_room(room - 1_000, 1_000, window, reply)  # 1,000 new bytes, at most 1,000 tokens: fit exactly
    with pytest.raises(team_task.ReviewRunEnded, match="200,000"):
        team_task.review_room(room - 1_000, 1_001, window, reply)


def test_the_review_models_windows_are_their_own():
    for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2", "claude-opus-5"):
        assert Settings._model_window(model) == 1_000_000, model
    assert Settings._model_window("claude-haiku-4-5") == Settings._model_window("unlisted") == 200_000


async def _review_turn(runner_env, monkeypatch, steps, usage, room=None, full=True, **limits):  # noqa: F811
    """A review role's run of ``steps`` with every model call reporting ``usage``, its ``limits`` (token_cap,
    max_tool_calls, max_rounds) given to run_turn, ending in ReviewRunEnded when ``full``: the world, how many
    messages each credit saw, what each preflight weighed (prompt, bytes) and the exception."""
    w = await team_world(runner_env, *steps)
    w.env.settings.context_window = room or 0
    w.model.usage = usage
    runner = w.env.runner
    runner._heart = SimpleNamespace(
        learn=AsyncMock(), db=w.db, subtasks=SimpleNamespace(mark_team_private_read=AsyncMock())
    )
    credited, weighed = [], []

    async def credit(_ctx, messages):
        credited.append(len(messages))

    real = team_task.review_room

    def review_room(prompt, new_bytes, window, reply):
        weighed.append((prompt, new_bytes))
        real(prompt, new_bytes, window, reply)

    monkeypatch.setattr(runner, "_review_credit", credit)
    monkeypatch.setattr(team_task, "review_room", review_room)
    root = uuid.uuid4()
    context = ExecutionContext(
        kind="subtask",
        subtask_id=uuid.uuid4(),
        team_task=team_task.TeamTask(uuid.uuid4(), root, 1, 1000),
        review=True,
        authority=AUTHORITY_INTERNAL,
        intention_id=root,
        root_intention_id=root,
    )
    report = {"type": "object", "properties": {}, "description": "d"}

    async def done(**_kw):
        return "ok", False

    turn = runner.run_turn(
        "s-review",
        "go",
        is_background=True,
        skip_episode=True,
        extra_tools={"submit_final_report": ({"name": "submit_final_report", "input_schema": report}, done)},
        context=context,
        **limits,
    )
    if not full:
        await turn
        return w, credited, weighed, None
    with pytest.raises(team_task.ReviewRunEnded) as raised:
        await turn
    return w, credited, weighed, raised.value


USED = {"input_tokens": 100, "output_tokens": 10}
FULL = {"input_tokens": 170_000, "cache_read_input_tokens": 10_000, "output_tokens": 10}  # 180,000 of 200,000: no room


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("limits", "why"),
    [
        ({"token_cap": 50}, "the run reached its token cap"),  # 110 used by the first request
        ({"token_cap": 10**9, "max_tool_calls": 1}, "the run reached its 1 tool calls"),
        ({"token_cap": 10**9, "max_rounds": 1}, "the run reached its 1 rounds"),
        ({"max_tool_calls": 1}, "the run reached its 1 tool calls"),  # no token cap: no request without tools either
        ({"max_rounds": 1}, "the run reached its 1 rounds"),
    ],
)
async def test_a_review_run_at_a_limit_ends_for_a_fresh_run_with_no_closing_request(
    runner_env,  # noqa: F811
    monkeypatch,
    limits,
    why,
):
    w, credited, _, ended = await _review_turn(runner_env, monkeypatch, [[use("list_tasks")]], USED, **limits)
    assert str(ended) == why and len(w.model.calls) == 1  # no closing request: a role not done reading is not forced
    assert credited == [len(w.model.calls[0]["messages"])]  # only what was sent counts; the last results never were


@pytest.mark.postgres_only
async def test_a_review_runs_request_after_words_is_weighed_and_counted_as_a_round(runner_env, monkeypatch):  # noqa: F811
    """The request that tells a role's run its words were not delivered is a request like any other: weighed before it
    goes, its usage and reading counted after, and a round of the run."""
    steps = [[say("The work is fine.")], [use("list_tasks")]]
    limits = {"token_cap": 10**9, "max_rounds": 2}
    w, credited, weighed, ended = await _review_turn(runner_env, monkeypatch, steps, USED, **limits)
    assert str(ended) == "the run reached its 2 rounds" and len(w.model.calls) == 2
    assert len(weighed) == 2 and credited == [len(c["messages"]) for c in w.model.calls]


@pytest.mark.postgres_only
@pytest.mark.parametrize("limits", [{"token_cap": 10**9, "max_rounds": 1}, {"token_cap": 50}])  # 110 used by one
async def test_a_review_runs_words_where_no_request_can_follow_end_it_as_before(runner_env, monkeypatch, limits):  # noqa: F811
    """At its last round or its token cap a role's run that ends with words is not nudged (no ReviewRunEnded for a
    request that could not go): it ends as before, without a report."""
    steps = [[say("The work is fine.")]]
    w, credited, _, _ = await _review_turn(runner_env, monkeypatch, steps, USED, full=False, **limits)
    assert len(w.model.calls) == 1 and len(credited) == 1


async def test_a_400_on_a_json_request_is_not_the_tool_windows():
    """Under the tool window a 400 is the window's and the request is sent again in full, except a team run's report
    as JSON: there the 400 is the format's, and it surfaces."""
    from nous.api.runner import AgentRunner

    class Status(Exception):
        status_code = 400

    class Window:
        def __init__(self):
            self.asked = []

        def request_tools(self):
            return []

        def request_messages(self, messages):
            return messages

        def refused(self, status):
            self.asked.append(status)
            return True

    calls = []

    async def call_api(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            error = RuntimeError("Anthropic SDK error: 400")
            error.__cause__ = Status()
            raise error
        return "sent again"

    runner = SimpleNamespace(_call_api=call_api, _tool_window_fallback=lambda *_a: None)
    window = Window()
    with pytest.raises(RuntimeError):
        asked = {"messages": [], "output_format": {"type": "json_schema"}}
        await AgentRunner._call_tool_api(runner, window, asked, None)
    assert window.asked == [] and len(calls) == 1
    calls.clear()
    assert await AgentRunner._call_tool_api(runner, window, {"messages": []}, None) == "sent again"
    assert window.asked == [400] and len(calls) == 2


@pytest.mark.postgres_only
async def test_a_review_runs_first_request_is_bounded_too(runner_env, monkeypatch):  # noqa: F811
    w, credited, weighed, _ = await _review_turn(runner_env, monkeypatch, [], FULL, room=20_000, token_cap=10**9)
    assert (len(w.model.calls), credited, [prompt for prompt, _ in weighed]) == (0, [], [0])


@pytest.mark.postgres_only
async def test_a_request_with_no_count_has_its_whole_prompt_weighed(runner_env, monkeypatch):  # noqa: F811
    steps = [[use("list_tasks")], [use("list_tasks")], [use("submit_final_report")]]
    w, _, weighed, _ = await _review_turn(runner_env, monkeypatch, steps, {}, full=False, token_cap=10**9)
    [(a, one), (b, two), (c, three)] = weighed
    assert (a, b, c) == (0, 0, 0) and three > two > one > 1_000  # the whole prompt each time, the results too
    assert len(w.model.calls) == 3
    # The same run in a window that holds the first two requests only: the guard stops the third, with no count.
    room = (two + three) // 2 + w.env.settings.max_tokens + team_task.REVIEW_CONTEXT_MARGIN
    w, _, weighed, ended = await _review_turn(runner_env, monkeypatch, steps, {}, room=room, token_cap=10**9)
    assert (len(w.model.calls), str(ended)) == (2, "the model's context is full: 1 results were not sent")
    assert w.model.calls[1]["messages"][-1]["content"][0]["content"] == team_task.REVIEW_NOT_SENT
    assert all(prompt == 0 for prompt, _ in weighed)  # no count from the model at any request


@pytest.mark.postgres_only
@pytest.mark.parametrize("blank", [{"output_tokens": 10}, dict.fromkeys(("input_tokens", "output_tokens"), 0)])
async def test_a_count_with_no_prompt_in_it_keeps_the_last_one(runner_env, monkeypatch, blank):  # noqa: F811
    """A response whose usage counts no prompt (its output only, or zeros) leaves the estimate where the last real
    count put it: the next request weighs that count and all that was added since, not nothing."""
    usage: dict = {}
    steps = [
        _plays(usage, {"input_tokens": 5_000, "output_tokens": 10}, [use("list_tasks")]),
        _plays(usage, blank, [use("list_tasks")]),
        _plays(usage, blank, [use("submit_final_report")]),
    ]
    _, _, weighed, _ = await _review_turn(runner_env, monkeypatch, steps, usage, full=False, token_cap=10**9)
    [(a, _whole), (b, one), (c, two)] = weighed
    assert (a, b, c) == (0, 5_000, 5_000) and two > one > 0  # the bytes since the counted request: two rounds' worth


@pytest.mark.postgres_only
async def test_a_larger_configured_window_never_raises_the_models_own(runner_env, monkeypatch):  # noqa: F811
    w, _, weighed, ended = await _review_turn(
        runner_env, monkeypatch, [[use("list_tasks")]], FULL, room=10**7, token_cap=10**9
    )  # claude-main is not listed: its window is 200,000, not NOUS_CONTEXT_WINDOW's 10,000,000
    assert len(w.model.calls) == 1 and weighed[-1][0] == 180_000 and "over the model's 200,000" in str(ended)


@pytest.mark.postgres_only
async def test_the_model_refusing_a_review_request_as_too_long_is_context_full(runner_env, monkeypatch):  # noqa: F811
    refused = RuntimeError("Anthropic API error (400): invalid_request_error - prompt is too long: 1001 > 1000")
    _, credited, _, full = await _review_turn(runner_env, monkeypatch, [refused], FULL, token_cap=10**9)
    assert "refused the request as too long" in str(full) and credited == []


async def _a_turn(runner_env, monkeypatch, review: bool, **settings):  # noqa: F811
    """One run of two model calls (a list_tasks call, then the report) with ``review`` on its context: how often the
    tool results were pruned and compressed."""
    from nous.api import runner as runner_module
    from nous.api.compaction import ConversationCompactor

    report = {"type": "object", "properties": {}, "description": "d"}

    async def done(**_kw):
        return "ok", False

    w = await team_world(runner_env, [use("list_tasks")], [use("submit_final_report")])
    for key, value in settings.items():
        setattr(w.env.settings, key, value)
    runner = w.env.runner
    runner._compactor = ConversationCompactor(w.env.settings)
    pruned, compressed = [], []
    runner._compactor.prune_tool_results = lambda messages: pruned.append(len(messages)) or []
    real = runner_module.smart_compress

    async def smart_compress(*args, **kwargs):
        compressed.append(args[0])
        return await real(*args, **kwargs)

    monkeypatch.setattr(runner_module, "smart_compress", smart_compress)
    runner._heart = SimpleNamespace(
        learn=AsyncMock(), db=w.db, subtasks=SimpleNamespace(mark_team_private_read=AsyncMock())
    )
    root = uuid.uuid4()
    context = ExecutionContext(
        kind="subtask",
        subtask_id=uuid.uuid4(),
        team_task=team_task.TeamTask(uuid.uuid4(), root, 1, 1000),
        review=review,
        authority=AUTHORITY_INTERNAL,
        intention_id=root,
        root_intention_id=root,
    )
    await runner.run_turn(
        f"s-{review}",
        "go",
        is_background=True,
        skip_episode=True,
        extra_tools={"submit_final_report": ({"name": "submit_final_report", "input_schema": report}, done)},
        context=context,
    )
    return pruned, compressed


@pytest.mark.postgres_only
@pytest.mark.parametrize("review", [True, False])
async def test_a_review_runs_tool_results_are_never_pruned_or_compressed(runner_env, monkeypatch, review):  # noqa: F811
    pruned, compressed = await _a_turn(runner_env, monkeypatch, review)
    assert (pruned == [], compressed == []) == (review, review), (pruned, compressed)


@pytest.mark.postgres_only
async def test_a_review_run_with_no_room_left_stops_before_its_next_call(runner_env, monkeypatch):  # noqa: F811
    with pytest.raises(team_task.ReviewRunEnded):
        await _a_turn(runner_env, monkeypatch, True, context_window=20_000)  # less than a reply and the margin
    await _a_turn(runner_env, monkeypatch, False, context_window=20_000)  # any other run: as before


async def _out_of_context(w, monkeypatch, served: list) -> str | None:  # noqa: F811
    """The running role's run receives ``served`` ([name, start, end]), runs out of context; then one step."""
    running = next(t for t in await turns(w) if t.state == "running")
    read: dict = {}
    for name, a, b in served:
        read.setdefault(name, []).append([a, b])
    await received(w, running, read)
    async with w.db.session() as s:
        run = await s.get(Subtask, running.run_id)

    async def run_turn(**_kwargs):
        raise team_task.ReviewRunEnded("the run's history needs about 990,000 tokens")

    monkeypatch.setattr(w.env.runner, "run_turn", run_turn)
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        await execute_hardened(run, "subtask-review", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings)
    finally:
        team_task.set_task_loader(None)
    return await step(w)


@pytest.mark.postgres_only
async def test_a_role_run_out_of_context_that_read_more_is_continued_not_failed(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    assert await _out_of_context(w, monkeypatch, [[w.rel, 0, 100]]) == "started the reviewer, exchange 1"
    [first, second] = await turns(w)
    assert (first.state, second.attempt, second.state) == ("failed", 2, "running")
    assert first.block.startswith(review_runs.CONTINUED + "the reviewer's run ended before its report")
    assert "ended before its report; what it received counts" in (await task_of(w, second)).brief
    # It read on past the first run: continued again. A continuation is not a failed try, so the retry is still there.
    assert await _out_of_context(w, monkeypatch, [[w.rel, 50, 200]]) == "started the reviewer, exchange 1"
    assert await answer(w, None) == "started the reviewer, exchange 1"  # malformed: retried once
    assert [(t.attempt, t.state) for t in await turns(w)] == [
        (1, "failed"),
        (2, "failed"),
        (3, "failed"),
        (4, "running"),
    ]


@pytest.mark.postgres_only
async def test_a_role_run_out_of_context_that_read_nothing_new_holds_the_review(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    assert await _out_of_context(w, monkeypatch, [[w.rel, 0, 100]]) == "started the reviewer, exchange 1"
    assert await _out_of_context(w, monkeypatch, [[w.rel, 10, 90]]) == "held: reviewer_unavailable"  # it would loop
    assert (await cycle_now(w)).hold_reason == "reviewer_unavailable"
    assert [(t.state, t.block) for t in await turns(w)][1] == (
        "failed",
        "the reviewer's run ended before its report: the run's history needs about 990,000 tokens",
    )


@pytest.mark.postgres_only
async def test_continuations_end_at_the_reading_ceiling_not_the_role_runs(runner_env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(review_runs, "READING_RUNS_MAX", review_runs.ROLE_RUNS_MAX + 1)
    w = await ready(runner_env, tmp_path)
    for n in range(1, review_runs.READING_RUNS_MAX + 1):
        assert await _out_of_context(w, monkeypatch, [[w.rel, 0, n]]) == "started the reviewer, exchange 1"
    assert await _out_of_context(w, monkeypatch, [[w.rel, 0, 99]]) == "held: reviewer_unavailable"
    assert len(await turns(w)) == review_runs.READING_RUNS_MAX + 1


@pytest.mark.postgres_only
async def test_continuations_use_no_role_run(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    for n in range(1, review_runs.ROLE_RUNS_MAX):
        assert await _out_of_context(w, monkeypatch, [[w.rel, 0, n]]) == "started the reviewer, exchange 1"
    assert await answer(w, {"verdict": "approve"}) == "started the critic, exchange 1"  # the sixth run, read whole
    agree = {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}
    assert await answer(w, agree) == "pass"


async def task_of(w, turn) -> TeamTask:
    async with w.db.session() as s:
        return await s.get(TeamTask, turn.task_id)


FIRST = {"input_tokens": 1_000, "output_tokens": 50}  # the request that brings the batch
SECOND = {  # the request that carries what fit: cache reads are not billed as input
    "input_tokens": 500,
    "cache_creation_input_tokens": 10_000,
    "cache_read_input_tokens": 20_000,
    "output_tokens": 300,
}
BILLED = (1_000 + 500 + 10_000, 50 + 300)


def _plays(usage: dict, now: dict, blocks: list):
    """A scripted step that answers ``blocks``, its call reporting ``now``: ``usage`` is the model's, set in place."""

    async def play(_kwargs):
        usage.clear()
        usage.update(now)
        return blocks

    return play


async def _goal_left(w) -> int:
    """What the goal has left as the review's next run is weighed (``_start_role``)."""
    t = tools(w)
    async with w.db.session() as s:
        session, goal = await s.get(GoalSession, w.row.id), await s.get(Goal, w.goal.id)
        return (await t._numbers(s, session, goal, await tasks_of(s, w.agent, session.id))).goal_left


async def _too_big_a_batch(runner_env, tmp_path, spare: int | None = None):  # noqa: F811
    """The reviewer's run through the executor: a response reading every page of SOURCE at once, in a window that holds
    about two, then a response with one more read. With ``spare``, the goal's budget is set before the run to leave
    the next run its token cap and ``spare`` tokens once both requests' billed tokens are counted. The world, the
    run's turn, the pages' spans in the order read and the tool results the second request carried (index, block)."""
    w = await ready(runner_env, tmp_path, text=SOURCE)
    w.env.settings.context_window = 80_000
    register_goal_file_tool(w.env.dispatcher, w.env.settings, w.db)
    [r1] = await turns(w)
    if spare is not None:
        async with w.db.session() as s:
            goal, task = await s.get(Goal, w.goal.id), await s.get(TeamTask, r1.task_id)
        # mutant: the run still reserves the goal's own task cap
        assert task.token_cap == review_runs.review_task_cap(goal, w.env.settings)
        left_after = await _goal_left(w) + task.token_cap - sum(BILLED)  # the run's hold released, its tokens spent
        total = goal.total_budget + review_runs.review_task_cap(goal, w.env.settings) + spare - left_after
        await set_goal(w, session_budget=5_000_000, total_budget=total, day_budget=total)
    lines, pages, after, at = SOURCE.splitlines(), [], "", (0, 0)
    while True:
        _head, _body, more, span = review_runs.page_span(w.rel, lines, *at)
        pages.append((after, span))
        if not more:
            break
        after = more.rsplit('after "', 1)[1].split('"', 1)[0]
        at = review_runs.place(lines, after)
    reads = [use("read_goal_file", path=w.rel, after=a) for a, _span in pages]
    w.model._steps += [
        _plays(w.model.usage, FIRST, reads),
        _plays(w.model.usage, SECOND, [use("read_goal_file", path=w.rel)]),
    ]
    async with w.db.session() as s:
        run = await s.get(Subtask, r1.run_id)
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    team_task.set_review_hooks(review_runs.hooks(w.db, w.env.settings))
    try:
        await execute_hardened(run, "subtask-review", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings)
    finally:
        team_task.set_task_loader(None)
        team_task.set_review_hooks(None)
    assert len(w.model.calls) == 2  # the second response's read was not run: no third request
    ids = {b["id"]: n for n, b in enumerate(reads)}
    carried = [
        b for b in w.model.calls[1]["messages"][-1]["content"] if isinstance(b, dict) and b.get("tool_use_id") in ids
    ]
    return w, r1, [span for _a, span in pages], [(ids[b["tool_use_id"]], b) for b in carried]


@pytest.mark.postgres_only
async def test_a_batch_of_reads_too_big_for_the_context_delivers_what_fits_and_goes_on(runner_env, tmp_path):  # noqa: F811
    """Every page read in one response, in a window that holds about two: the pages that fit are sent and count, the
    rest come back as not sent and stay staged, the run ends after the request that carried them with both requests'
    tokens on it, and the role goes on in a fresh run, not held."""
    w, r1, spans, carried = await _too_big_a_batch(runner_env, tmp_path)
    sent = [n for n, b in carried if b["content"] != team_task.REVIEW_NOT_SENT]
    unsent = [n for n, b in carried if b["content"] == team_task.REVIEW_NOT_SENT]
    assert sent and unsent and sorted(sent + unsent) == list(range(len(spans)))  # each page that fits, in order
    async with w.db.session() as s:
        coverage = (await s.scalar(select(GoalReviewTurn).where(GoalReviewTurn.task_id == r1.task_id))).coverage
        run = await s.get(Subtask, r1.run_id)
    assert coverage["read"][w.rel] == [list(p) for p in review_runs.merged([spans[n] for n in sent])]
    assert [(e["file"], tuple(e["span"])) for e in coverage["staged"]] == [(w.rel, spans[n]) for n in unsent]
    assert run.error == f"ReviewRunEnded: the model's context is full: {len(unsent)} results were not sent"
    assert (run.tokens_in, run.tokens_out) == BILLED
    assert await step(w) == "started the reviewer, exchange 1"  # a continuation, not a hold
    [first, again] = await turns(w)
    assert first.block.startswith(review_runs.CONTINUED) and again.state == "running"


@pytest.mark.postgres_only
@pytest.mark.parametrize("spare, then", [(0, "started the reviewer, exchange 1"), (-1, "held: no_capacity")])
async def test_both_requests_tokens_weigh_on_the_next_runs_budget(runner_env, tmp_path, spare, then):  # noqa: F811
    """The run that ends with its context full has spent both requests' tokens: a goal left with the next run's cap
    after them goes on; one token less holds (counting only the first request's would leave 10,800 more)."""
    w, *_ = await _too_big_a_batch(runner_env, tmp_path, spare)
    assert await step(w) == then
