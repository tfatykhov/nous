"""Team sessions coordinate the plan, assignments and owner decisions."""

from __future__ import annotations

import uuid

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import goal_row, goal_tools, journal, reset_goal_report_channel  # noqa: F401
from sqlalchemy import update
from test_goal_teams_ask import ASK, TWICE, proposals, turn
from test_goal_teams_assign import assign, finish, runs, world
from test_goals_done import _turn

from nous.api.execution_context import ExecutionContext
from nous.brain import continuation
from nous.goals import tools
from nous.storage.models import GoalSession, Intention, IntentionProposal


def test_plan_dependencies_survive_validation():
    entry = {"text": "Send the report", "waits_for": ["s1"]}
    assert tools._entries([entry]) == [entry]


async def _request(w):
    async with w.db.session() as s:
        request = IntentionProposal(
            agent_id=w.agent,
            root_id=w.root.id,
            intention_id=w.root.id,
            tool=continuation.TASK_START,
            arguments={},
            rationale="Start it?",
            state="pending",
            claim_token=uuid.uuid4(),
        )
        s.add(request)
        await s.commit()
        return request.id


@pytest.mark.postgres_only
async def test_team_claim_waits_for_member_and_owner(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    note, _plan = goal_tools(w, w.goal, w.row)
    assert not (await assign(w))[1]
    said, error = await note(kind="done_claim", text="All finished")
    assert error and "task" in said
    await finish(w, (await runs(w))[0])
    await _request(w)
    said, error = await note(kind="done_claim", text="All finished")
    assert error and "owner" in said
    assert (await goal_row(w, w.goal)).state == "active" and not await journal(w, w.goal, "done_claim")


@pytest.mark.postgres_only
async def test_same_turn_cannot_claim_done_after_staging_a_start_request(runner_env, tmp_path):  # noqa: F811
    claim = use("goal_note", kind="done_claim", text="All finished")
    w = await world(runner_env, tmp_path, *TWICE, [claim], [ASK])
    assert await turn(w) is not None
    assert (await goal_row(w, w.goal)).state == "active"
    assert not await journal(w, w.goal, "done_claim")
    assert "waiting for an owner decision" in str(w.model.calls[-1])
    assert [request.state for request in await proposals(w)] == ["pending"]


@pytest.mark.postgres_only
async def test_confirm_closes_team_session_and_owner_work(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    note, _plan = goal_tools(w, w.goal, w.row)
    assert not (await note(kind="done_claim", text="All finished"))[1]
    request = await _request(w)
    async with w.db.session() as s:
        await s.execute(update(Intention).where(Intention.id == w.root.id).values(state="awaiting_owner"))
        await s.commit()
    await w.store.confirm_done(w.goal.id, actor="owner")
    async with w.db.session() as s:
        closed = await s.get(GoalSession, w.row.id)
        assert closed.ended_at and "confirmed" in closed.summary.lower()
        assert (await s.get(IntentionProposal, request)).state == "cancelled"
        assert (await s.get(Intention, w.root.id)).state != "awaiting_owner"


@pytest.mark.postgres_only
async def test_team_step_waits_for_a_check_before_sending(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    _note, plan = goal_tools(w, w.goal, w.row)
    assert not (await plan(steps=[{"text": "Check totals"}, {"text": "Send report", "waits_for": ["s1"]}]))[1]
    w.env.runner.set_team_outward_check(w.chain.outward_refusal)
    ctx = ExecutionContext(
        kind="continuation",
        authority="internal_only",
        intention_id=w.root.id,
        root_intention_id=w.root.id,
        coordinator=True,
    )
    for name in ("send_email", "send_file", "mcp__sample__post"):
        result = await w.env.runner._dispatch_with_ledger(
            ctx,
            name,
            {},
            session_id="test-team",
            ledger=None,
            keys_this_turn=set(),
            dag_node_id=None,
            turn_number=1,
            is_background=True,
        )
        assert result.is_error and "s2 waits for s1" in result.text
    assert "s1" in await w.chain.outward_refusal(w.root.id)
    for deps in (["s2"], ["s3"]):
        assert (await plan(steps=[{"id": "s1", "waits_for": deps}]))[1]
    assert not (await plan(steps=[{"id": "s1", "status": "closed", "evidence": [f"subtask:{w.root.source_id}"]}]))[1]
    assert await w.chain.outward_refusal(w.root.id) is None


@pytest.mark.postgres_only
async def test_a_goal_without_a_team_keeps_its_completion_flow(runner_env):  # noqa: F811
    w = await _turn(runner_env)
    request = await _request(w)
    assert not (await w.note(kind="done_claim", text="Finished"))[1]
    await w.store.confirm_done(w.goal.id, actor="owner")
    async with w.db.session() as s:
        assert (await s.get(GoalSession, w.row.id)).ended_at is None
        assert (await s.get(IntentionProposal, request)).state == "pending"
