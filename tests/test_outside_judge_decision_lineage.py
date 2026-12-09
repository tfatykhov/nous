"""F118 dj-3: a decision's record holds the later work tied to it outside the session that recorded it (real Postgres).

A goal's sessions and their ids are made by the real driver (``goals_support``); the calls by the real recorder. The
work of a later session of the same goal is read (``via`` ``same_goal``), and so is a call elsewhere that names the
decision's id (``names_decision``); another session's unrelated work and work past ``LINKED_WINDOW`` are not.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import active, reset_goal_report_channel, started, world  # noqa: F401
from sqlalchemy import func, text, update
from test_outside_judge_evidence import _build, _call, _decision, _recorder

from nous.judge import evidence
from nous.storage.models import Goal, GoalSession, Intention, Subtask

pytestmark = pytest.mark.postgres_only


async def _two_sessions(w):
    """A goal whose session 1 ended (its root marked expired) and whose session 2 started: ``(row_1, root_2,
    row_2)``."""
    goal = await active(w)
    _root_1, row_1 = await started(w, goal)
    async with w.db.session() as s:  # session 1 ended a day ago with its task done; the goal is due again
        day_ago = func.clock_timestamp() - timedelta(days=1)
        two_days_ago = func.clock_timestamp() - timedelta(days=2)
        ended = {"started_at": two_days_ago, "ended_at": day_ago, "outcome": "step_closed"}
        await s.execute(update(GoalSession).where(GoalSession.id == row_1.id).values(**ended))
        await s.execute(update(Subtask).where(Subtask.agent_id == w.agent).values(status="completed"))
        await s.execute(update(Goal).where(Goal.id == goal.id).values(next_wake_at=day_ago))
        await s.execute(update(Intention).where(Intention.id == row_1.root_id).values(root_expired_at=day_ago))
        await s.commit()
    root_2, row_2 = await started(w, goal)
    assert row_2.n == 2
    return row_1, root_2, row_2


async def _clean(w) -> None:
    async with w.db.session() as s:
        for table in ("brain.decisions", "nous_system.tool_call_log"):
            await s.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": w.agent})
        await s.commit()


@pytest.mark.parametrize("recorded_in", ["thread", "first_task"])
async def test_a_decisions_proof_in_a_later_session_of_its_goal_is_read(runner_env, recorded_in):  # noqa: F811
    w = await world(runner_env)
    try:
        row_1, root_2, row_2 = await _two_sessions(w)
        other_root, _other_row = await started(w, await active(w, title="Plan the trip"))
        # The session the decision was recorded in: session 1's thread, or its first task's run.
        own = f"intent-{row_1.root_id}" if recorded_in == "thread" else f"subtask-{row_1.first_subtask_id.hex[:8]}"
        t0 = row_2.started_at + timedelta(seconds=5)
        decision_id = await _decision(w.db, w.agent, session_id=own, created_at=t0)
        writer, recorder = _recorder(w.db, w.agent)
        _call(recorder, own, "read_file", t0 + timedelta(seconds=1), index=0)
        # Session 2: its thread, and its first task's run (tied by the task's id, not by the session's name).
        _call(recorder, f"intent-{root_2.id}", "bash", t0 + timedelta(minutes=1), result="backup moved", index=1)
        task_run = f"subtask-{row_2.first_subtask_id.hex[:8]}"
        recorder.record(
            _call_record(task_run, "write_file", t0 + timedelta(minutes=2), subtask_id=row_2.first_subtask_id)
        )
        # Elsewhere: a call that names the decision, one that does not, and session 2's work past the window.
        named = {"decision": str(decision_id), "check": "nightly job"}
        _call(recorder, "sess-x", "web_fetch", t0 + timedelta(minutes=3), index=3, tool_input=named)
        # Session 2 shows the result and names the decision: it is named (ranked first), not only the goal's.
        _call(recorder, f"intent-{root_2.id}", "run_check", t0 + timedelta(minutes=6), index=7, tool_input=named)
        _call(recorder, "sess-y", "send_email", t0 + timedelta(minutes=4), index=4)
        _call(recorder, f"intent-{other_root.id}", "web_search", t0 + timedelta(minutes=5), index=6)  # another goal
        late = t0 + evidence.LINKED_WINDOW + timedelta(hours=1)
        _call(recorder, f"intent-{root_2.id}", "delete_file", late, index=5)
        await writer.drain(10)

        built = await _build(w.db, w.agent, decision_id, t0 + timedelta(days=20))
        calls = [item for item in built.record.evidence if item["source"] == "tool_call"]
        got = sorted((item["tool"], item.get("via")) for item in calls)
        assert got == [
            ("bash", "same_goal"),
            ("read_file", None),
            ("run_check", "names_decision"),
            ("web_fetch", "names_decision"),
            ("write_file", "same_goal"),
        ]
        # names_decision is the first tie kept under the budget (test_named_work_ranks_first_then_own_work_...).
        assert evidence._TIE_RANK["names_decision"] < min(evidence._TIE_RANK[None], evidence._TIE_RANK["same_goal"])
        # Session 2's two calls, and its first task, started just before the decision (in the look-back).
        assert (built.counts["same_goal"], built.counts["names_decision"], built.counts["tool_calls"]) == (3, 2, 1)
        [task] = [item for item in built.record.evidence if item["source"] == "spawned_task"]
        assert (task["via"], task["before_decision"]) == ("same_goal", True)
        assert '"via": "same_goal"' in evidence.render_record(built.record)
    finally:
        await _clean(w)


async def test_a_decision_without_a_session_is_judged_on_the_calls_that_name_it(runner_env):  # noqa: F811
    w = await world(runner_env)
    try:
        t0 = (await active(w)).created_at
        decision_id = await _decision(w.db, w.agent, created_at=t0)
        writer, recorder = _recorder(w.db, w.agent)
        named = {"decision": str(decision_id)}
        _call(recorder, "sess-x", "bash", t0 + timedelta(minutes=1), index=0, tool_input=named)
        _call(recorder, "sess-x", "resolve_decisions", t0 + timedelta(minutes=2), index=1, tool_input=named)
        await writer.drain(10)
        built = await _build(w.db, w.agent, decision_id, t0 + timedelta(hours=1))
        assert built.counts["link"] == "none"
        # Resolving the decision is not work: it carries the grade itself.
        assert [(i["tool"], i["via"]) for i in built.record.evidence] == [("bash", "names_decision")]
    finally:
        await _clean(w)


def test_named_work_ranks_first_then_own_work_then_the_goals_and_the_label_is_rendered():
    items = [
        {"source": "tool_call", "tool": "a", "status": "ok", "via": "same_goal", "at": 3.0},
        {"source": "tool_call", "tool": "b", "status": "ok", "via": "names_decision", "at": 2.0},
        {"source": "tool_call", "tool": "c", "status": "ok", "at": 1.0},
        {"source": "tool_call", "tool": "d", "status": "error", "is_error": True, "via": "same_goal", "at": 0.5},
    ]
    ranked = sorted(items, key=evidence._rank)
    # By tie first, so a direct reference is never crowded out by the goal's errors or side effects.
    assert [item["tool"] for item in ranked] == ["b", "c", "d", "a"]
    assert "via" not in evidence._render_item(items[2]) and evidence._render_item(items[0])["via"] == "same_goal"


def test_within_a_tie_the_decisions_later_work_ranks_before_its_look_back():
    items = [
        {
            "source": "tool_call",
            "tool": "early_error",
            "status": "error",
            "is_error": True,
            "at": 1.0,
            "before_decision": True,
        },
        {"source": "tool_call", "tool": "later_ok", "status": "ok", "at": 5.0},
        {
            "source": "tool_call",
            "tool": "goal_early",
            "status": "ok",
            "via": "same_goal",
            "at": 2.0,
            "before_decision": True,
        },
        {"source": "tool_call", "tool": "goal_later", "status": "ok", "via": "same_goal", "at": 6.0},
    ]
    ranked = [item["tool"] for item in sorted(items, key=evidence._rank)]
    assert ranked == ["later_ok", "early_error", "goal_later", "goal_early"]


def _call_record(session_id, tool, at, *, subtask_id: uuid.UUID):
    from nous.observability.tool_calls import ToolCallRecord

    return ToolCallRecord(
        call_index=2,
        work_kind="conversation",
        tool_name=tool,
        tool_name_called=tool,
        outcome="ok",
        session_id=session_id,
        context_kind="background",
        input_text="{}",
        result_preview="done",
        is_error=False,
        error_text=None,
        started_at=at,
        subtask_id=subtask_id,
    )
