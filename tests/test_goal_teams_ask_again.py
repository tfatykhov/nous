"""When the owner is asked about a task the check stopped twice: while a yes could start it, again after a yes that came
when it could not; and what a yes says and marks."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from f099_support import env_factory, inbox_rows, intention_of, make_root, record, runner_env, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from test_goal_teams_ask import ASK, asked, proposals, turn, yes
from test_goal_teams_assign import (
    FOUND,
    OUT,
    PRIVATE,
    Client,
    assign,
    end_session,
    finish,
    rows,
    runs,
    set_goal,
    tools,
    world,
)
from test_goal_teams_carrier import DROP
from test_goal_teams_tools import IDENTITIES, MAKE, OTHER
from test_goal_tool_grants_boot import GRANTS

from nous.api import tool_classes
from nous.autonomy import tool_guard
from nous.autonomy.tool_guard import ToolGuard
from nous.brain import continuation
from nous.goals import chain
from nous.goals.team_tools import StartInDoubt, TeamTools
from nous.goals.tools import GoalSessionRef
from nous.heart.schemas import CensorInput
from nous.heart.subtasks import MAX_PENDING
from nous.storage.models import GoalSession, IntentionProposal, TeamTask

pytestmark = pytest.mark.postgres_only

SAID = "the brief: Find what Tool A costs"


async def stopped(w, *, on=None, **over) -> TeamTask:
    """Task 1 of the session, stopped twice, with nobody asked."""
    on = on or tools(w, client=Client(FOUND))
    await assign(w, OUT, on=on, **over)
    await assign(w, OUT, on=on, task=1, **over)
    async with w.db.session() as s:
        query = select(TeamTask).where(TeamTask.session_id == on._ref.session_id, TeamTask.n == 1)
        task = (await s.execute(query)).scalar_one()
    assert task.not_started == "found_twice"
    return task


def asking(w, *, on=None) -> tuple[TeamTools, list[dict]]:
    """A turn's tools that can ask, and what they asked."""
    on = on or tools(w, arrival_n=5)
    seen: list[dict] = []

    async def ask_owner(arguments, _why):
        seen.append(arguments)

    on.ask_owner = ask_owner
    return on, seen


# ---- the moments a yes could not start it -------------------------------------------------------------------------


async def _queue(w):
    w.env.settings.goals_queue_headroom = MAX_PENDING

    async def free():
        w.env.settings.goals_queue_headroom = 2

    return "the queue is full", free


async def _names(w):
    assert not (await assign(w, PRIVATE, on=tools(w, arrival_n=8)))[1]
    await set_goal(w, team_size=1)

    async def free():
        await set_goal(w, team_size=3)

    return "1 of 1 members are working", free


# No "busy" moment: giving a held task's member other work drops the held task (test_goal_teams_held_dropped).
MOMENTS = {"queue": _queue, "names": _names}


@pytest.mark.parametrize("moment", MOMENTS)
async def test_it_is_asked_about_when_a_yes_could_start_it_and_not_before(runner_env, tmp_path, moment):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await stopped(w)
    words, free = await MOMENTS[moment](w)
    on, seen = asking(w)
    text, is_error = await on.team_status()
    assert not is_error and "Task 1 is not put to the owner now: " in text and words in text and seen == []
    await free()
    assert "The owner is asked whether to start task 1" in (await on.team_status())[0]
    assert [a["task"] for a in seen] == [1]


@pytest.mark.parametrize("moment", MOMENTS)
async def test_a_yes_that_came_when_it_could_not_start_is_asked_for_again(runner_env, tmp_path, moment):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path, [use("team_status")], [ASK])
    words, free = await MOMENTS[moment](w)
    done = await yes(w, proposal)
    assert done.state == "failed" and words in done.error
    await free()
    assert await turn(w) is not None
    first, second = await proposals(w)
    assert (first.state, second.state) == ("failed", "pending") and second.arguments == first.arguments
    assert (await yes(w, second)).state == "executed"
    assert len([t for t in await rows(w) if t.n == 1 and t.run_id is not None]) == 1


@pytest.mark.parametrize("action", ["abort", "refuse"])
async def test_a_censor_refusal_after_yes_is_final(runner_env, tmp_path, action):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    await w.env.heart.add_censor(CensorInput(trigger_pattern="kettle", reason="no kettles", action=action))
    done = await yes(w, proposal)
    assert done.state == "failed" and "no kettles" in done.error
    on, seen = asking(w)
    await on.team_status()
    assert not seen and not await runs(w)


@pytest.mark.parametrize("stored_error", ["Error: Censor veto:\n[truncated]", "Error: Subtask rejected by censor: old"])
async def test_persisted_censor_refusals_stay_final(runner_env, tmp_path, stored_error):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    async with w.db.session() as s:
        await s.execute(
            update(IntentionProposal)
            .where(IntentionProposal.id == proposal.id)
            .values(state="failed", error=stored_error)
        )
        await s.commit()
    on, seen = asking(w)
    await on.team_status()
    assert not seen


@pytest.mark.parametrize("answer", ["rejected", "expired"])
async def test_a_no_and_a_lapse_are_final(runner_env, tmp_path, answer):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    async with w.db.session() as s:
        await s.execute(update(IntentionProposal).where(IntentionProposal.id == proposal.id).values(state=answer))
        await s.commit()
    on, seen = asking(w)
    text, _ = await on.team_status()
    assert seen == [] and "The owner is asked" not in text and "not put to the owner" not in text


@pytest.mark.parametrize(("rounds", "is_asked"), [(2, False), (3, True)])
async def test_it_is_not_asked_about_when_no_round_would_be_left(runner_env, tmp_path, rounds, is_asked):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, planning_rounds=rounds)
    await stopped(w)
    on, seen = asking(w)
    text, _ = await on.team_status()
    assert (len(seen) == 1) is is_asked and ("the last planning round" in text) is not is_asked


async def test_the_lowest_number_of_rounds_that_asks_is_one_a_yes_starts_at(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    await set_goal(w, planning_rounds=3)  # the turn that asked was the first
    assert (await yes(w, proposal)).state == "executed"


async def test_a_session_that_has_ended_asks_nothing(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await stopped(w)
    await end_session(w)
    on, seen = asking(w)
    assert "this session has ended" in (await on.team_status())[0] and seen == []


async def test_a_text_that_changed_is_never_asked_about(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await stopped(w)
    await set_goal(w, done_when="Something else")
    on, seen = asking(w)
    assert "changed since it was checked" in (await on.team_status())[0] and seen == []


async def test_to_ask_counts_no_activation_of_a_censor(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await stopped(w)
    on, seen = asking(w)

    async def gate(*_args):
        raise AssertionError("the censors were read")

    monkeypatch.setattr(w.env.heart, "check_censors", gate)
    assert "The owner is asked" in (await on.team_status())[0] and len(seen) == 1


# ---- one of several -----------------------------------------------------------------------------------------------


async def test_one_that_cannot_be_put_keeps_no_other_back_and_is_said(runner_env, tmp_path, caplog):  # noqa: F811
    w = await world(runner_env, tmp_path)
    for n in (1, 2, 3):
        on = tools(w, arrival_n=n, client=Client(FOUND))
        await assign(w, OUT, on=on, member=f"R {n}")
        await assign(w, OUT, on=on, member=f"R {n}", task=n)
    on, seen = asking(w)
    put = on.ask_owner
    fails = {1: continuation.ProposalRefused("the call is too long."), 2: RuntimeError("the size of the kettle")}

    async def ask_owner(arguments, why):
        if arguments["task"] in fails:
            raise fails.pop(arguments["task"])
        await put(arguments, why)

    on.ask_owner = ask_owner
    text, is_error = await on.team_status()
    assert not is_error and [a["task"] for a in seen] == [3]
    assert "Task 1 is not put to the owner now: the call is too long. Call" in text
    assert "Task 2 is not put to the owner now: it failed." in text and "kettle" not in caplog.text
    assert (await on.team_status())[0].count("The owner is asked whether") == 2  # the next call tries them again


async def test_a_long_list_of_tools_is_cut_in_the_request(runner_env, tmp_path):  # noqa: F811
    many = [f"mcp__pics__{'x' * 50}{n:02d}" for n in range(20)]
    w = await world(runner_env, tmp_path)
    task = await stopped(w)
    on, seen = asking(w)

    async def judged(*_args, **_kwargs):
        return None

    on._judged = judged
    said = await on._ask_about(SimpleNamespace(**{**vars(task), "tools": many}), "why", 2)
    assert "The owner is asked" in said and seen[0]["may_use"] == [*many[:8], "and 12 more"] and seen[0]["found"] == 2
    assert len(continuation.render_arguments(seen[0])) < continuation.PROPOSAL_ARGS_MAX_CHARS


# ---- what a yes says ----------------------------------------------------------------------------------------------


async def test_a_start_that_breaks_after_its_commit_is_one(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    real = TeamTools._start

    async def start(self, *args, **kwargs):
        await real(self, *args, **kwargs)
        raise ConnectionError(SAID)

    monkeypatch.setattr(TeamTools, "_start", start)
    done = await yes(w, proposal)
    [run] = await runs(w)
    assert done.state == "executed" and f"run {run.id}" in done.result and "othing was started" not in done.result


async def test_recovery_marks_the_turn_after_finding_a_committed_run(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    task = await stopped(w)
    args = {"task": task.n, "text_hash": task.text_hash}
    assert (await tools(w).start_asked(args))[1]
    recovery = tools(w)

    async def lost_reply(_args):
        raise ConnectionError("reply lost")

    monkeypatch.setattr(recovery, "_start_asked", lost_reply)
    assert (await recovery.start_asked(args))[1]
    assert recovery._outside


async def test_a_start_that_breaks_before_its_commit_says_so(runner_env, tmp_path, monkeypatch, caplog):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path, [use("team_status")], [ASK])

    async def after(*_args):
        raise ConnectionError(SAID)

    with monkeypatch.context() as m:
        m.setattr(TeamTools, "_after", after)
        done = await yes(w, proposal)
    assert done.state == "failed" and "nothing was started" in done.error and await runs(w) == []
    assert "Tool A" not in caplog.text + done.error
    assert await turn(w) is not None  # and it can be asked about again
    assert [p.state for p in await proposals(w)] == ["failed", "pending"]


async def test_a_start_whose_outcome_cannot_be_read_is_in_doubt(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    caplog,
):
    w, proposal = await asked(runner_env, tmp_path)

    async def broken(*_args, **_kwargs):
        raise ConnectionError(SAID)

    monkeypatch.setattr(TeamTools, "_start", broken)
    monkeypatch.setattr(TeamTools, "_locked", broken)
    with pytest.raises(StartInDoubt):
        await w.chain.start_task(w.root.id, w.root.id, proposal.arguments)
    done = await yes(w, proposal)
    assert done.state == "failed" and "StartInDoubt" in done.error and "othing was started" not in done.error
    assert "Tool A" not in caplog.text


# ---- the mark of a turn that runs meanwhile -----------------------------------------------------------------------


@pytest.mark.parametrize("answered", [True, False])
async def test_a_yes_during_a_turn_marks_what_the_turn_stores_from_then_on(
    runner_env,  # noqa: F811
    tmp_path,
    answered,
):
    learn = use("learn_fact", content="Tool A costs 12 units", category="tool")

    async def said_yes(_kwargs):
        if answered:
            assert (await yes(w, proposal)).state == "executed"
        return [learn]

    w, proposal = await asked(runner_env, tmp_path, [learn], said_yes, [DROP])
    seen = []

    async def learn_fact(**kwargs):
        seen.append(kwargs.get("_outside_report", False))
        return {"content": [{"type": "text", "text": "ok"}]}

    w.env.dispatcher.register("learn_fact", learn_fact, {"type": "object", "properties": {}, "description": "d"})
    assert not (await assign(w, PRIVATE, on=tools(w, arrival_n=8)))[1]
    [run] = await runs(w)
    await finish(w, run)
    await record(w.env, await intention_of(w.env, "subtask", run.id))  # another member's result
    assert await turn(w) is not None
    assert seen == [False, answered]


async def _while_it_is_judged(w, monkeypatch, begin):
    real = TeamTools._judged

    async def judged(self, *args, **kwargs):
        await begin()
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(TeamTools, "_judged", judged)


async def _before_its_commit(w, monkeypatch, begin, *, breaks=False):
    real = w.db.session

    class Held:
        def __init__(self):
            self._inner = real()

        async def __aenter__(self):
            s = await self._inner.__aenter__()
            commit = s.commit

            async def held():
                starts = any(isinstance(row, TeamTask) and row.run_id for row in s.identity_map.values())
                if starts:
                    await begin()
                await commit()
                if starts and breaks:
                    raise RuntimeError(SAID)

            s.commit = held
            return s

        async def __aexit__(self, *exc):
            return await self._inner.__aexit__(*exc)

    monkeypatch.setattr(w.chain, "_db", SimpleNamespace(session=Held))


@pytest.mark.parametrize("moment", [_while_it_is_judged, _before_its_commit])
async def test_a_turn_that_begins_while_the_start_is_under_way_is_marked(runner_env, tmp_path, monkeypatch, moment):  # noqa: F811
    w = await world(runner_env, tmp_path)
    task = await stopped(w)
    turns = []

    async def begin():
        if not turns:
            turns.append(await w.chain.turn_context(w.root.id))
            assert not turns[0].outside_runs and not turns[0].outside  # its rows were read before

    await moment(w, monkeypatch, begin)
    text, started = await w.chain.start_task(w.root.id, w.root.id, {"task": 1, "text_hash": task.text_hash})
    assert started and bool(turns[0].outside), text


async def test_a_turn_that_begins_before_a_commit_that_lands_and_then_breaks_is_marked(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    w = await world(runner_env, tmp_path)
    task = await stopped(w)
    turns, before = [await w.chain.turn_context(w.root.id)], []

    async def begin():
        before.append(bool(turns[0].outside))
        turns.append(await w.chain.turn_context(w.root.id))

    await _before_its_commit(w, monkeypatch, begin, breaks=True)
    text, started = await w.chain.start_task(w.root.id, w.root.id, {"task": 1, "text_hash": task.text_hash})
    assert started and before == [True], text
    assert not turns[1].outside_runs and bool(turns[1].outside)


@pytest.mark.parametrize("starts", [True, False])
async def test_a_start_between_a_turns_reads_marks_it_and_a_turn_without_one_is_not(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    starts,
):
    w = await world(runner_env, tmp_path)
    task = await stopped(w)
    real = chain.online_runs

    async def online_runs(*args):
        found = await real(*args)
        if starts:
            assert (await w.chain.start_task(w.root.id, w.root.id, {"task": 1, "text_hash": task.text_hash}))[1]
        return found

    monkeypatch.setattr(chain, "online_runs", online_runs)
    turn_now = await w.chain.turn_context(w.root.id)
    assert bool(turn_now.outside) is starts and not turn_now.outside_runs


async def test_the_turn_after_the_start_reads_it_from_the_rows(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    task = await stopped(w)
    assert (await w.chain.start_task(w.root.id, w.root.id, {"task": 1, "text_hash": task.text_hash}))[1]
    later = await w.chain.turn_context(w.root.id)
    assert bool(later.outside) and len(later.outside_runs) == 1


# ---- what may still be given --------------------------------------------------------------------------------------


@pytest.fixture
def connected(monkeypatch):
    monkeypatch.setattr(tool_classes, "_MCP_TOOLS", dict.fromkeys(IDENTITIES, True))
    monkeypatch.setattr(tool_classes, "_MCP_IDENTITIES", dict(IDENTITIES))
    before = tool_guard.current()
    tool_guard.install(ToolGuard())
    yield
    tool_guard.install(before)


async def allow(w, name, identity=None):
    given = identity or IDENTITIES.get(name)
    await w.store.grant_tool(w.goal.id, name, given, actor="owner", proof="owner")


async def revoke(w, name):
    await w.store.revoke_tool(w.goal.id, name, actor="owner", proof="owner")


async def _same(_w, _name):
    pass


async def _revoked(w, name):
    await revoke(w, name)


async def _moved(_w, name):
    tool_classes._MCP_IDENTITIES[name] = OTHER


async def _elsewhere(w, name):
    await revoke(w, name)
    tool_classes._MCP_IDENTITIES[name] = OTHER
    await allow(w, name, OTHER)


@pytest.mark.parametrize(
    ("names", "change", "words"),
    [
        (["browser_task"], _same, None),
        (["browser_task"], _revoked, "only when the owner allowed it to this goal"),
        ([MAKE, "write_file"], _same, None),
        ([MAKE, "write_file"], _revoked, "only when the owner allowed it to this goal"),
        ([MAKE, "write_file"], _moved, "cannot be used now"),
        ([MAKE, "write_file"], _elsewhere, "changed since it was checked"),
    ],
)
async def test_a_yes_starts_a_task_only_with_what_the_goal_is_allowed_now(
    runner_env,  # noqa: F811
    tmp_path,
    connected,
    names,
    change,
    words,
):
    w = await world(runner_env, tmp_path, **GRANTS)
    await allow(w, names[0])
    task = await stopped(w, tools=names)
    await change(w, names[0])
    text, started = await tools(w).start_asked({"task": 1, "text_hash": task.text_hash})
    assert started is (words is None) and (words or "was given to") in text, text
    found = await runs(w)
    assert len(found) == (0 if words else 1)
    if not words:
        assert found[0].metadata_["worker"]["tools"] == sorted({*names, "read_skill"})


async def test_a_yes_is_held_to_the_servers_condition_as_an_assignment_is(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    task = await stopped(w)
    w.env.settings.stable_tool_set_enabled = False
    text, started = await tools(w).start_asked({"task": 1, "text_hash": task.text_hash})
    assert not started and "depend on its frame on this server" in text and await runs(w) == []


# ---- another session of the goal ----------------------------------------------------------------------------------


async def test_the_task_of_another_session_is_not_this_ones(runner_env, tmp_path):  # noqa: F811
    """Two sessions of one goal, each with a task 1 of the same text."""
    w = await world(runner_env, tmp_path)
    root = await make_root(w.env)
    later = GoalSession(
        id=uuid.uuid4(),
        agent_id=w.agent,
        goal_id=w.goal.id,
        n=2,
        trigger="timer",
        first_subtask_id=uuid.UUID(root.source_id),
        root_id=root.id,
        team=True,
    )
    await end_session(w)
    async with w.db.session() as s:
        s.add(later)
        await s.commit()
        await s.refresh(later)
    ref = GoalSessionRef(w.goal.id, later.id, 2, root.id, later.started_at, team=True)

    def second(**over):
        made = tools(w, **over)
        made._ref = ref
        return made

    task = await stopped(w, on=second(client=Client(FOUND)))
    text, started = await tools(w).start_asked({"task": 1, "text_hash": task.text_hash})
    assert not started and "not the one that was asked about" in text  # the first session has no task 1
    on, seen = asking(w)
    assert "not put to the owner" not in (await on.team_status())[0] and seen == []  # nor one to ask about
    async with w.db.session() as s:
        s.add(
            IntentionProposal(
                agent_id=w.agent,
                intention_id=w.root.id,
                root_id=w.root.id,
                arrival_id=None,
                tool=continuation.TASK_START,
                arguments={"task": 1, "text_hash": task.text_hash},
                rationale="r",
                state="staged",
                claim_token=uuid.uuid4(),
            )
        )
        await s.commit()
    on, seen = asking(w, on=second())
    await on.team_status()
    assert len(seen) == 1  # a request of the first session is none of this one's
    text, started = await second().start_asked({"task": 1, "text_hash": task.text_hash})
    assert started, text


async def test_a_request_of_another_session_does_not_keep_this_one_from_asking(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    other = await make_root(w.env)
    async with w.db.session() as s:
        await s.execute(update(IntentionProposal).where(IntentionProposal.id == proposal.id).values(root_id=other.id))
        await s.commit()
    on, seen = asking(w)
    await on.team_status()
    assert len(seen) == 1


# ---- what a chat turn is shown ------------------------------------------------------------------------------------


async def test_the_row_a_chat_turn_is_shown_holds_no_quote(runner_env, tmp_path):  # noqa: F811
    ask = use(
        "resolve_intention", decision="ask", note="It names the size of the kettle.", progress=False, confidence=0.7
    )
    w, proposal = await asked(runner_env, tmp_path, ask=ask)
    [row] = [r for r in await inbox_rows(w.env) if r.msg_type == "PROPOSAL"]
    assert "Task 1: Find the price\nMember: Researcher 1" in row.body
    assert "Details found: 1. They are on the Teams screen." in row.body
    assert "kettle" not in row.body + row.title and "kettle" in proposal.rationale


@pytest.mark.parametrize("repeat", [False, True])
async def test_offer_without_web_once_before_asking_the_owner(runner_env, tmp_path, monkeypatch, repeat):  # noqa: F811
    from nous import team_task, worker_options
    from nous.api.execution_context import ExecutionContext
    from nous.goals.team_tools import TASK_ASSIGN_SCHEMA

    w = await world(runner_env, tmp_path)
    monkeypatch.setattr(team_task, "box_ready", lambda: True)
    w.env.settings._box_mode = "on"
    await set_goal(w, memory_companies=["Claude"], sandbox=True, sandbox_net="open")
    client = Client(FOUND)
    lead, seen = asking(w, on=tools(w, client=client))
    text, error = await assign(w, OUT, on=lead)
    assert not error and "without web access" not in text and not seen
    text, error = await assign(w, OUT, task=1, on=lead)
    assert not error and "without web access" in text and "web_fetch" in text and "web_search" in text, text
    assert not seen and not await runs(w)
    assert "must look something up" in TASK_ASSIGN_SCHEMA["description"]
    [held] = await rows(w)
    assert held.not_started == "found_twice"
    lead, seen = asking(w, on=tools(w, arrival_n=2, client=client))
    status, error = await lead.team_status()
    assert not error and "without web access" not in status and not seen
    if repeat:
        _, error = await assign(w, OUT, task=1, brief="Different text", on=lead)
        assert error and not seen
        text, error = await assign(w, OUT, task=1, on=lead)
        assert not error and "owner is asked" in text, text
        await lead.team_status()
        assert len(seen) == 1 and seen[0]["text_hash"] == held.text_hash
        assert not await runs(w) and (await rows(w))[0].not_started == "found_twice"
    else:
        text, error = await assign(w, OUT, tools=["read_skill"], on=lead)
        assert not error and not seen, text
        old, new = await rows(w)
        assert old.not_started == "dropped" and old.text_hash == held.text_hash and new.side != "out"
        [run] = await runs(w)
        ctx = ExecutionContext.for_subtask(run, "subtask-1")
        assert ctx.team_task and ctx.box is None and ctx.worker_tools == {"read_skill"}
        for name in ("web_fetch", "web_search", "browser_task", "box_run", "box_keep", "bash"):
            assert not worker_options.may_call(ctx.worker_tools, name)
    assert len(client.payloads) == 2


@pytest.mark.parametrize("other", ["box_run", "box_keep", "browser_task", "unapproved", "unset"])
async def test_no_web_offer_when_still_online_or_company_unapproved(runner_env, tmp_path, monkeypatch, other):  # noqa: F811
    from nous import team_task

    w = await world(runner_env, tmp_path)
    monkeypatch.setattr(team_task, "box_ready", lambda: True)
    w.env.settings._box_mode = "on"
    companies = {"unapproved": ["Elsewhere"], "unset": None}.get(other, ["Claude"])
    await set_goal(w, memory_companies=companies, sandbox=True, sandbox_net="open")
    if other == "browser_task":
        await w.store.grant_tool(w.goal.id, other, None, actor="owner", proof="owner")
    names = ["web_fetch"] if other in ("unapproved", "unset") else ["web_fetch", other]
    lead, seen = asking(w, on=tools(w, client=Client(FOUND)))
    assert not (await assign(w, OUT, tools=names, on=lead))[1]
    text, error = await assign(w, OUT, tools=names, task=1, on=lead)
    assert not error and "without web access" not in text and len(seen) == 1, text
    assert not await runs(w)


async def test_unchanged_web_repeat_needs_an_actual_owner_yes(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_ask import TWICE

    w = await world(runner_env, tmp_path, *TWICE, TWICE[1], [ASK])
    await set_goal(w, memory_companies=["Claude"])
    assert await turn(w) is not None
    offered = str(w.model.calls[2]["messages"][-1])
    assert "without web access" in offered and "owner is asked" not in offered
    assert "owner is asked" in str(w.model.calls[3]["messages"][-1])
    [proposal] = await proposals(w)
    [held] = await rows(w)
    assert proposal.state == "pending" and proposal.arguments["text_hash"] == held.text_hash
    assert held.check_rounds == 2 and not await runs(w)
    await yes(w, proposal)
    [run] = await runs(w)
    [started] = await rows(w)
    assert started.run_id == run.id and started.text_hash == held.text_hash
