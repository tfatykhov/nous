"""The log of a team's sessions: made after the fact from the rows that hold what was said, each line once, and cleared
90 days after the goal ended."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import test_goal_teams_assign as assigning
from f099_support import claim, commit_ask, env_factory, runner_env, stage, use  # noqa: F401
from goals_support import active, first_result, reset_goal_report_channel, started  # noqa: F401
from sqlalchemy import select, update
from team_support import team_task
from test_goal_teams_carrier import DROP
from test_goal_teams_work import run_row, world

from nous import main
from nous.brain import continuation
from nous.events import Event
from nous.goals import team_log
from nous.goals.driver import GoalDriver
from nous.goals.team_log import CLEARED, TeamLog, clear_old, copy_session, refusal_text, task_lines
from nous.goals.team_tools import FAILED
from nous.goals.team_work import tasks_of
from nous.observability.tool_calls import BoundedWriter, ToolCallRecorder
from nous.storage.models import Goal, GoalSession, IntentionProposal, Subtask, TeamMessage, TeamTask, ToolCallLog

pytestmark = pytest.mark.postgres_only

AT = datetime(2026, 11, 30, 9, tzinfo=UTC)


async def copy(w, row=None) -> int:
    return await copy_session(w.db, w.agent, w.env.settings, (row or w.row).id)


async def lines(w, kind=None) -> list[TeamMessage]:
    query = select(TeamMessage).where(TeamMessage.agent_id == w.agent).order_by(TeamMessage.at, TeamMessage.id)
    if kind is not None:
        query = query.where(TeamMessage.kind == kind)
    async with w.db.session() as s:
        return list((await s.execute(query)).scalars())


async def end_run(w, run, at=AT, **values) -> None:
    values = {"status": "completed", "final_outcome": "completed", "attempts": 1, "completed_at": at, **values}
    async with w.db.session() as s:
        await s.execute(update(Subtask).where(Subtask.id == run.id).values(**values))
        await s.commit()


async def end_goal(w, *, days: float) -> None:
    async with w.db.session() as s:
        ended = datetime.now(UTC) - timedelta(days=days)
        values = {"state": "done", "pause_reason": None, "next_wake_at": None, "finished_at": ended}
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(**values))
        await s.commit()


# ---- each kind -----------------------------------------------------------------------------------------------------


async def test_the_start_a_task_and_its_report(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env)
    w.env.settings.workspace_dir = str(tmp_path)
    run, task = await run_row(w, w.root)
    folder = tmp_path / "intentions" / str(w.root.id) / "tasks" / "1"
    folder.mkdir(parents=True)
    (folder / "tool-a.md").write_text("x")
    await end_run(w, run, report_jsonb={"summary": "Tool A costs 12 units.", "findings": ["12 units"]})
    assert await copy(w) == 3
    [start] = await lines(w, "goal")
    assert (start.sender, start.recipient, start.source_key) == ("You", "Coordinator", f"goal:{w.row.id}")
    assert w.goal.title in start.body and w.goal.done_when in start.body and start.at == w.row.started_at
    [given] = await lines(w, "task")
    assert (given.sender, given.recipient, given.task_id) == ("Coordinator", "Researcher 1", task.id)
    assert given.source_key == f"task:{task.id}:1"
    assert given.body == "Task 1: Read\nRead about Tool A\nDone when: the price is known"
    [report] = await lines(w, "report")
    assert (report.sender, report.recipient, report.task_id) == ("Researcher 1", "Coordinator", task.id)
    assert report.source_key == f"report:{run.id}" and report.at == AT and report.files == ["tool-a.md"]
    assert report.body.startswith("Tool A costs 12 units.\nFindings:")


async def test_a_run_that_is_not_over_or_was_cancelled_reports_nothing(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, _task = await run_row(w, w.root)
    await copy(w)
    assert await lines(w, "report") == []
    await end_run(w, run, status="cancelled", final_outcome="cancelled")
    await copy(w)
    assert await lines(w, "report") == []
    await end_run(w, run, status="failed", final_outcome="timed_out", error="out of time")
    await copy(w)
    assert [m.body for m in await lines(w, "report")] == ["Ran out of time, did not finish."]


@pytest.mark.parametrize(
    ("outcome", "error", "said"),
    [
        ("errored", "stopped by a restart", "Stopped by a restart, did not finish."),
        (
            "errored",
            "the text changed\nafter it was checked.",
            "Did not finish: the text changed after it was checked.",
        ),
        ("errored", None, "Did not finish."),
        ("incomplete_no_terminal", "no report", "Ended without a report."),
        ("validation_failed", "bad", "Its report could not be used."),
    ],
)
async def test_a_run_that_failed_says_how_in_a_sentence(runner_env, outcome, error, said):  # noqa: F811
    w = await world(runner_env)
    run, _task = await run_row(w, w.root)
    await end_run(w, run, status="failed", final_outcome=outcome, error=error)
    await copy(w)
    assert [m.body for m in await lines(w, "report")] == [said]


def test_a_refused_assignment_names_tools_by_their_labels_and_no_ordinary_word():
    assert refusal_text("Error: only_tools: web_search and bash are refused. Nothing was started.") == (
        'Not given: "Search the web" and "Run commands" are refused.'
    )
    assert refusal_text("Error: commit to the brief") == "Not given: commit to the brief"
    assert "Error" not in refusal_text(FAILED.format(tool="task_assign"))


async def test_the_first_tasks_split_is_its_report(runner_env):  # noqa: F811
    w = await world(runner_env)
    await first_result(w, w.root, body="Two readers and a writer.")
    await copy(w)
    [report] = await lines(w, "report")
    assert (report.sender, report.task_id, report.body) == ("First task", None, "Two readers and a writer.")


async def asked(w, *, answer=None):
    """One approval request, from a decision turn of the session."""
    await first_result(w, w.root)
    got = await claim(w.env, w.root.id)
    proposal_id = await stage(w.env, got)
    await commit_ask(w.env, got, note="May I publish the page?")
    if answer is not None:
        async with w.db.session() as s:
            await s.execute(update(IntentionProposal).where(IntentionProposal.id == proposal_id).values(**answer))
            await s.commit()
    return proposal_id


async def test_what_the_owner_was_asked_to_allow(runner_env):  # noqa: F811
    w = await world(runner_env)
    proposal_id = await asked(w)
    await copy(w)
    [request] = await lines(w, "ask_owner")
    assert (request.sender, request.recipient, request.source_key) == ("Coordinator", "You", f"ask:{proposal_id}")
    assert request.body.startswith("Asks to use: Send mail\n") and "Snow" in request.body


async def test_auto_approval_is_not_attributed_to_the_owner(runner_env):  # noqa: F811
    w = await world(runner_env)
    await asked(w, answer={"state": "approved", "decided_by": "system:auto-approval", "decided_at": AT})
    await copy(w)
    [answer] = await lines(w, "answer")
    assert (answer.sender, answer.body) == ("Nous", "Send mail: Approved automatically.")


async def test_a_question_and_the_owners_answer(runner_env):  # noqa: F811
    w = await world(runner_env)
    await first_result(w, w.root)
    await commit_ask(w.env, await claim(w.env, w.root.id), note="May I publish the page?")
    await copy(w)
    [question] = await lines(w, "ask_owner")
    assert (question.sender, question.recipient, question.body) == ("Coordinator", "You", "May I publish the page?")
    async with w.db.session() as s:
        question_id = uuid.UUID(question.source_key.removeprefix("ask:"))
        await continuation.record_answer(
            s, w.agent, question_id, text="Yes, go on.", actor="owner", settings=w.env.settings
        )
        await s.commit()
    await copy(w)
    [answer] = await lines(w, "answer")
    assert (answer.sender, answer.recipient, answer.body) == ("You", "Coordinator", "Yes, go on.")


@pytest.mark.parametrize(
    ("state", "said"),
    [
        ("approved", [("You", "Yes, once.")]),
        ("executing", [("You", "Yes, once.")]),
        ("executed", [("You", "Yes, once."), ("Nous", "It was done.")]),
        ("failed", [("You", "Yes, once."), ("Nous", "It did not work. no such address")]),
        ("rejected", [("You", "No.")]),
        ("expired", [("Nous", "No answer came in time, so it was not done.")]),
        ("cancelled", [("Nous", "Cancelled with the work it belonged to.")]),
    ],
)
async def test_what_came_of_a_request(runner_env, state, said):  # noqa: F811
    w = await world(runner_env)
    by = "system" if state in ("expired", "cancelled") else "owner"  # as their writers leave an unanswered one
    values = {
        "state": state,
        "decided_by": by,
        "decided_at": AT,
        "executed_at": AT + timedelta(minutes=1),
        "error": "no such address",
    }
    proposal_id = await asked(w, answer=values)
    await copy(w)
    got = await lines(w, "answer")
    assert sorted((m.sender, m.body.removeprefix("Send mail: ")) for m in got) == sorted(said)
    assert {m.source_key.rsplit(":", 1)[0] for m in got} == {f"answer:{proposal_id}"}
    assert await copy(w) == 0


async def test_a_request_the_owner_never_saw_has_no_line(runner_env):  # noqa: F811
    w = await world(runner_env)
    await asked(w, answer={"state": "staged"})
    await copy(w)
    assert not [m for m in await lines(w, "ask_owner") if "Asks to use" in m.body]
    async with w.db.session() as s:  # dropped before it was shown
        await s.execute(
            update(IntentionProposal)
            .where(IntentionProposal.agent_id == w.agent)
            .values(state="expired", arrival_id=None)
        )
        await s.commit()
    await copy(w)
    assert not [m for m in await lines(w) if "Send mail" in m.body]


async def test_the_owners_notes_of_the_session_and_no_others(runner_env):  # noqa: F811
    w = await world(runner_env)
    await w.store.add_note(w.goal.id, "Leave Tool C out.", actor="owner")
    await w.store.extend_deadline(w.goal.id, days=1, actor="owner")  # the journal's row of it is no note
    async with w.db.session() as s:
        await s.execute(
            update(GoalSession).where(GoalSession.id == w.row.id).values(ended_at=datetime.now(UTC), outcome="no_step")
        )
        await s.commit()
    await w.store.add_note(w.goal.id, "For the next one.", actor="owner")
    await copy(w)
    assert [(m.sender, m.body) for m in await lines(w, "note")] == [("You", "Leave Tool C out.")]


async def test_a_refused_assignment_and_no_other_call(runner_env):  # noqa: F811
    w = await world(runner_env)
    session_id = f"intent-{w.root.id}"
    base = {
        "agent_id": w.agent,
        "session_id": session_id,
        "call_index": 0,
        "work_kind": "continuation",
        "tool_name": "task_assign",
        "tool_name_called": "task_assign",
        "outcome": "error",
        "is_error": True,
        "error_text": "Error: Researcher 1 is still on task 2. Nothing was started.",
        "started_at": AT,
    }
    async with w.db.session() as s:
        call = ToolCallLog(**base)
        s.add_all(
            [
                call,
                ToolCallLog(**{**base, "tool_name": "read_file"}),
                ToolCallLog(**{**base, "is_error": False, "error_text": None, "result_preview": "Task 1 was given"}),
                ToolCallLog(**{**base, "session_id": f"intent-{uuid.uuid4()}"}),
            ]
        )
        await s.commit()
        call_id = call.id
    await copy(w)
    [limit] = await lines(w, "limit")
    assert (limit.source_key, limit.sender, limit.at) == (f"limit:{call_id}", "Nous", AT)
    assert limit.body == "Not given: Researcher 1 is still on task 2."


async def test_a_request_that_was_allowed_and_then_not_run_says_both(runner_env):  # noqa: F811
    w = await world(runner_env)
    values = {"state": "cancelled", "decided_at": AT, "decided_by": "owner"}
    await asked(w, answer=values)
    await copy(w)
    said = [(m.sender, m.body.removeprefix("Send mail: ")) for m in await lines(w, "answer")]
    assert sorted(said) == [("Nous", "Cancelled with the work it belonged to."), ("You", "Yes, once.")]


@pytest.mark.parametrize(
    "text", ['password="hunter2secretvalue"', 'api_key: "Zq8rT2vLw9xKp4"', "to=x password=hunter2secretvalue"]
)
async def test_a_text_of_a_call_is_redacted_before_it_is_made_json(runner_env, text):  # noqa: F811
    w = await world(runner_env)
    await first_result(w, w.root)
    got = await claim(w.env, w.root.id)
    body = {"to": "friend@example.com", "subject": "Snow", "body": text}
    await stage(w.env, got, arguments=body)
    await commit_ask(w.env, got)
    await copy(w)
    [request] = await lines(w, "ask_owner")
    assert "hunter2" not in request.body and "Zq8rT2vLw9xKp4" not in request.body and "Snow" in request.body


async def test_questions_and_notes_of_another_session_are_not_this_ones(runner_env):  # noqa: F811
    w = await world(runner_env)
    other = await active(w, team=True, title="Other")
    root, row = await started(w, other)
    await first_result(w, root)
    await commit_ask(w.env, await claim(w.env, root.id), note="From the other session?")
    await copy(w)
    assert await lines(w, "ask_owner") == [] and await lines(w, "note") == []  # the journal's own rows are no notes
    await copy(w, row)
    assert [(m.session_id, m.body) for m in await lines(w, "ask_owner")] == [(row.id, "From the other session?")]


async def test_at_most_so_many_refusals_of_a_session_are_copied(runner_env, monkeypatch):  # noqa: F811
    w = await world(runner_env)
    monkeypatch.setattr(team_log, "LIMITS_MAX", 2)
    base = {
        "agent_id": w.agent,
        "session_id": f"intent-{w.root.id}",
        "work_kind": "continuation",
        "tool_name": "task_assign",
        "tool_name_called": "task_assign",
        "outcome": "error",
        "is_error": True,
    }
    async with w.db.session() as s:
        for k in range(3):
            at = AT + timedelta(minutes=k)
            s.add(ToolCallLog(**base, call_index=k, error_text=f"Error: refusal {k}", started_at=at))
        await s.commit()
    await copy(w)
    assert [m.body for m in await lines(w, "limit")] == ["Not given: refusal 0", "Not given: refusal 1"]


# ---- what is copied, and when --------------------------------------------------------------------------------------


async def test_copied_twice_it_is_written_once_and_a_late_row_is_added(runner_env):  # noqa: F811
    w = await world(runner_env)
    run, _task = await run_row(w, w.root)
    assert await copy(w) == 2
    before = [(m.id, m.body) for m in await lines(w)]
    assert await copy(w) == 0
    await end_run(w, run, result="Done.")
    assert await copy(w) == 1
    assert [(m.id, m.body) for m in await lines(w)][: len(before)] != [] and len(await lines(w)) == 3
    assert {(m.id, m.body) for m in await lines(w)} >= set(before)


async def test_a_session_that_ran_before_the_log_is_rebuilt_in_full(runner_env):  # noqa: F811
    """Every round of every task, from the tasks' rows alone, with its own time: as if each had been copied as it went.
    What it needs of a task is not changed by anything that happens to its run."""
    w = await world(runner_env)
    rounds = [
        {
            "member": "Researcher 2",
            "title": "Read B",
            "brief": f"round {k}",
            "done_when": "known",
            "tools": ["web_search"],
            "inputs": [],
            "side": "out",
            "model": "claude-x",
            "at": (AT + timedelta(minutes=k)).isoformat(),
        }
        for k in (1, 2)
    ]
    run, _one = await run_row(w, w.root, n=1)
    async with w.db.session() as s:
        s.add_all(
            [
                team_task(w, w.goal, w.row, None, 2, not_started="found", check_rounds=1, round_at=AT, brief="first"),
                team_task(w, w.goal, w.row, uuid.uuid4(), 3, rounds=rounds, check_rounds=3, round_at=AT),
                team_task(
                    w,
                    w.goal,
                    w.row,
                    None,
                    4,
                    not_started="found_twice",
                    check_rounds=2,
                    rounds=rounds[:1],
                    continues_n=3,
                ),
            ]
        )
        await s.commit()
        views = await tasks_of(s, w.agent, w.row.id)
        wanted = {line.key: (line.at, line.recipient, line.body) for v in views for line in task_lines(v.task)}
    assert len(wanted) == 1 + 1 + 3 + 2
    await end_run(w, run, result="Done.", error="late")
    async with w.db.session() as s:
        await s.execute(update(TeamTask).where(TeamTask.agent_id == w.agent, TeamTask.n == 1).values(lost_runs=1))
        await s.commit()
    await copy(w)
    got = {m.source_key: (m.at, m.recipient, m.body) for m in await lines(w, "task")}
    assert got == wanted
    by_body = {m.body: m.recipient for m in await lines(w, "task")}
    assert by_body["Task 2: t\nfirst\nDone when: d"] == "Check"  # it went to the check, not to the member
    assert by_body["Task 3: Read B\nround 1\nDone when: known"] == "Check"
    assert by_body["Task 3: t\nb\nDone when: d"] == "Researcher 1"
    assert by_body["Task 4, redoing task 3: t\nb\nDone when: d"] == "Check"


async def test_a_retried_task_keeps_the_line_of_its_first_round(runner_env):  # noqa: F811
    w = await world(runner_env)
    task_id = uuid.uuid4()
    async with w.db.session() as s:
        s.add(team_task(w, w.goal, w.row, None, 1, id=task_id, not_started="found", check_rounds=1, round_at=AT))
        await s.commit()
    await copy(w)
    [first] = await lines(w, "task")
    async with w.db.session() as s:
        task = await s.get(TeamTask, task_id)
        earlier = {"title": task.title, "brief": task.brief, "done_when": task.done_when, "at": AT.isoformat()}
        task.rounds, task.brief, task.round_at = [earlier], "shorter", AT + timedelta(minutes=5)
        task.run_id, task.not_started = uuid.uuid4(), None
        await s.commit()
    assert await copy(w) == 1
    one, two = await lines(w, "task")
    assert (one.id, one.body, one.recipient) == (first.id, first.body, "Check")
    assert (two.recipient, two.at) == ("Researcher 1", AT + timedelta(minutes=5)) and "shorter" in two.body


async def test_a_text_is_redacted_before_it_is_cut(runner_env):  # noqa: F811
    w = await world(runner_env)
    secret = "sk-ant-" + "a1B2" * 10
    brief = "x" * (team_log.BODY_MAX - 30) + " " + secret
    run, _task = await run_row(w, w.root, brief=brief)
    await end_run(w, run, result=f"The key is {secret}. " + "y" * 9000)
    await copy(w)
    for line in await lines(w):
        assert len(line.body) <= team_log.BODY_MAX and "sk-ant-" not in line.body, line.kind
    assert len((await lines(w, "report"))[0].body) == team_log.BODY_MAX


async def test_another_agents_session_and_one_without_a_team_are_not_copied(runner_env):  # noqa: F811
    w = await world(runner_env)
    goal = await active(w, title="No team")
    _root, plain = await started(w, goal)
    assert await copy(w, plain) == 0
    assert await copy_session(w.db, f"other-{uuid.uuid4().hex[:6]}", w.env.settings, w.row.id) == 0
    assert await lines(w) == []


async def test_copies_at_once_write_each_line_once(runner_env, monkeypatch):  # noqa: F811
    w = await world(runner_env)
    await run_row(w, w.root)
    real, gate = team_log.lines_of, asyncio.Barrier(3)

    async def together(*args, **kwargs):
        found = await real(*args, **kwargs)
        await gate.wait()  # each has read before any writes
        return found

    monkeypatch.setattr(team_log, "lines_of", together)
    written = await asyncio.gather(copy(w), copy(w), copy(w))
    assert sum(written) == 2 and len(await lines(w)) == 2


async def test_a_row_its_lines_cannot_be_made_from_leaves_the_others(runner_env, caplog):  # noqa: F811
    w = await world(runner_env)
    run, _task = await run_row(w, w.root, n=1)
    await end_run(w, run, result="Done.")
    private = "the words of the brief"
    rounds = [{"title": "t", "brief": private, "done_when": "d"}]  # no time
    async with w.db.session() as s:
        s.add(team_task(w, w.goal, w.row, uuid.uuid4(), 2, rounds=rounds, check_rounds=1))
        await s.commit()
    assert await copy(w) == 3
    assert sorted(m.kind for m in await lines(w)) == ["goal", "report", "task"]
    said = [r.getMessage() for r in caplog.records if "were not made" in r.getMessage()]
    assert len(said) == 1 and "task 2" in said[0] and private not in caplog.text


async def test_a_failed_write_says_no_text_of_the_lines(runner_env, monkeypatch, caplog):  # noqa: F811
    w = await world(runner_env)
    await run_row(w, w.root, brief="the words of the brief")
    # A body the table refuses: the statement fails with its parameters in hand.
    monkeypatch.setattr(team_log, "redact_output", lambda text: f"{text}\x00")
    log = TeamLog(w.db, w.agent, w.env.settings)
    assert await log.tick() == 0
    await log.on_arrival(Event(type="intention.arrival_decided", agent_id=w.agent, data={"root_id": str(w.root.id)}))
    assert "was not copied" in caplog.text and str(w.row.id) in caplog.text
    assert "the words of the brief" not in caplog.text


async def test_a_copy_that_fails_leaves_the_others_and_never_raises(runner_env, monkeypatch):  # noqa: F811
    w = await world(runner_env)
    log = TeamLog(w.db, w.agent, w.env.settings)
    real = team_log.lines_of

    async def broken(*_args, **_kwargs):
        raise RuntimeError("no")

    monkeypatch.setattr(team_log, "lines_of", broken)
    assert await log.tick() == 0
    await log.on_arrival(Event(type="intention.arrival_decided", agent_id=w.agent, data={"root_id": str(w.root.id)}))
    await log.on_arrival(Event(type="intention.arrival_decided", agent_id=w.agent, data={}))
    assert await lines(w) == []
    monkeypatch.setattr(team_log, "lines_of", real)
    assert await log.tick() == 1


async def test_a_committed_arrival_is_copied_and_a_log_that_fails_changes_nothing_in_it(
    runner_env,  # noqa: F811
    monkeypatch,
):
    w = await world(runner_env)
    log = TeamLog(w.db, w.agent, w.env.settings)
    await first_result(w, w.root)
    got = await claim(w.env, w.root.id)
    done = await commit_ask(w.env, got)
    event = Event(type="intention.arrival_decided", agent_id=w.agent, data={"root_id": str(w.root.id)})
    monkeypatch.setattr(team_log, "insert", None)
    await log.on_arrival(event)
    assert done is not None and await lines(w) == []
    async with w.db.session() as s:
        states = await s.execute(select(team_log.Intention.state).where(team_log.Intention.root_id == w.root.id))
        assert set(states.scalars()) == {continuation.STATE_AWAITING_OWNER}
    monkeypatch.undo()
    await log.on_arrival(event)
    assert {m.kind for m in await lines(w)} == {"goal", "report", "ask_owner"}


async def test_the_copy_is_bound_to_the_event_of_a_committed_arrival(runner_env):  # noqa: F811
    w = await world(runner_env)
    bound = {}
    bus = SimpleNamespace(on=lambda event_type, handler: bound.update({event_type: handler}))
    built = main._build_goals(w.env.settings, database=w.db, heart=w.env.heart, continuation_runner=w.cont, bus=bus)
    assert bound == {"intention.arrival_decided": built.team_log.on_arrival}
    assert "bus=bus" in inspect.getsource(main).split("goal_driver = _build_goals(", 1)[1].split("\n    )", 1)[0]


async def test_a_refusal_the_record_of_calls_kept_is_copied(runner_env):  # noqa: F811
    """Through the real turn and the real record: the first line of what the coordinator was told, and no brief."""
    asked = {"title": "Run it", "brief": "Run the kettle script.", "done_when": "it ran", "tools": ["bash"]}
    w = await world(runner_env, [use("task_assign", member="Runner 1", **asked)], [DROP])
    writer = BoundedWriter("test")
    w.env.runner.set_tool_call_recorder(ToolCallRecorder(writer, w.db, w.agent, w.env.settings))
    await first_result(w, w.root)
    assert await w.cont.run_arrival(w.root.id) is not None
    await writer.drain(5.0)
    await copy(w)
    [limit] = await lines(w, "limit")
    assert limit.body == (
        'Not given: "Run commands" cannot be given to a member. Commands are only for a goal that has the sandbox. '
        "Running any command is not allowed on this server."
    )


async def test_the_rounds_an_assignment_writes_are_the_lines_of_the_log(runner_env, tmp_path):  # noqa: F811
    """A task the check found details in, tried again and started, as ``task_assign`` writes it."""
    w = await assigning.world(runner_env, tmp_path)
    turn = assigning.tools(w, client=assigning.Client(assigning.FOUND, assigning.CLEAN))
    await assigning.assign(w, assigning.OUT, on=turn)
    await assigning.assign(w, assigning.OUT, on=turn, task=1, brief="Find what Tool A costs.")
    assert await copy(w) > 0
    one, two = await lines(w, "task")
    assert (one.recipient, two.recipient) == ("Check", "Researcher 1") and one.at < two.at
    assert one.body == f"Task 1: Find the price\n{assigning.BRIEF}\nDone when: The price is known"
    assert two.body == "Task 1: Find the price\nFind what Tool A costs.\nDone when: The price is known"
    assert [m.kind for m in await lines(w) if m.sender == "Check"] == ["check", "check"]


async def test_every_session_is_looked_at_in_turn(runner_env, monkeypatch):  # noqa: F811
    w = await world(runner_env)
    log = TeamLog(w.db, w.agent, w.env.settings)
    monkeypatch.setattr(team_log, "BATCH", 2)
    old = datetime.now(UTC) - timedelta(days=3)
    async with w.db.session() as s:
        for n in range(2, 7):
            s.add(
                GoalSession(
                    agent_id=w.agent,
                    goal_id=w.goal.id,
                    n=n,
                    trigger="timer",
                    first_subtask_id=uuid.uuid4(),
                    started_at=old,
                    ended_at=old,
                    outcome="no_step",
                    team=True,
                )
            )
        await s.commit()
    seen = []
    for _tick in range(4):
        found = await log._sessions()
        assert w.row.id in found  # the open one, each time
        seen.append({x for x in found if x != w.row.id})
    assert [len(x) for x in seen] == [2, 2, 1, 2]
    assert len(seen[0] | seen[1] | seen[2]) == 5 and seen[3] == seen[0]


async def test_the_drivers_tick_copies(runner_env):  # noqa: F811
    w = await world(runner_env)
    driver = GoalDriver(
        w.db, w.env.settings, w.env.heart, w.store, w.cont, team_log=TeamLog(w.db, w.agent, w.env.settings)
    )
    real = driver.team_log.tick

    async def after_the_lock():
        assert not driver._tick_lock.locked()
        return await real()

    driver.team_log.tick = after_the_lock
    await driver.tick()
    assert [m.kind for m in await lines(w)] == ["goal"]


# ---- 90 days -------------------------------------------------------------------------------------------------------


async def test_the_texts_are_cleared_90_days_after_the_goal_ended(runner_env):  # noqa: F811
    w = await world(runner_env)
    rounds = [{"title": "Read", "brief": "an earlier text", "done_when": "known", "at": AT.isoformat()}]
    run, task = await run_row(w, w.root)
    async with w.db.session() as s:
        await s.execute(update(TeamTask).where(TeamTask.id == task.id).values(rounds=rounds))
        await s.commit()
    await end_run(w, run, result="Done.")
    await copy(w)
    before = await lines(w)
    assert await clear_old(w.db, w.agent) == 0  # the goal goes on
    await end_goal(w, days=89)
    assert await clear_old(w.db, w.agent) == 0 and all(m.body for m in await lines(w))
    await end_goal(w, days=91)
    assert await clear_old(w.db, w.agent) == 1
    after = await lines(w)
    assert [m.id for m in after] == [m.id for m in before]
    assert all(m.body == "" and m.body_cleared_at is not None for m in after)
    async with w.db.session() as s:
        row = await s.get(TeamTask, task.id)
        assert (row.brief, row.done_when, row.title, row.member) == (CLEARED, CLEARED, task.title, task.member)
        assert row.rounds == [{**rounds[0], "brief": CLEARED, "done_when": CLEARED}] and row.run_id == run.id
    assert await clear_old(w.db, w.agent) == 0  # nothing left to clear


async def test_nothing_is_copied_for_a_goal_whose_texts_are_past_their_time(runner_env):  # noqa: F811
    w = await world(runner_env)
    await end_goal(w, days=91)
    assert await copy(w) == 0 and await TeamLog(w.db, w.agent, w.env.settings)._sessions() == []
    await end_goal(w, days=10)
    assert await copy(w) == 1


async def test_clearing_runs_once_an_hour_and_again_after_it_failed(runner_env, monkeypatch):  # noqa: F811
    w = await world(runner_env)
    log = TeamLog(w.db, w.agent, w.env.settings)
    calls = []

    async def clearing(*_args):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("no")

    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(team_log, "clear_old", clearing)
    monkeypatch.setattr(team_log.time, "monotonic", lambda: clock.now)
    for moved in (0, 1, 1, team_log.CLEAR_SECONDS):
        clock.now += moved
        await log.tick()
    assert len(calls) == 3
