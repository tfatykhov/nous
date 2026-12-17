"""Team sessions coordinate the plan, assignments and owner decisions."""

from __future__ import annotations

import uuid

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import goal_row, goal_tools, journal, reset_goal_report_channel  # noqa: F401
from sqlalchemy import update
from test_goal_teams_ask import ASK, TWICE, proposals, turn
from test_goal_teams_assign import OUT, assign, finish, runs, world
from test_goal_teams_assign import tools as assign_tools
from test_goals_done import _turn

from nous import team_task
from nous.api.execution_context import DeliveryRefused, ExecutionContext
from nous.brain import continuation
from nous.goals import review_flow, tools
from nous.storage.models import Goal, GoalSession, Intention, IntentionProposal


@pytest.fixture(autouse=True)
def _review_off(monkeypatch):
    """These are the finishes and deliveries with the owner's team review off (tests/test_team_review_finish.py has
    them on)."""
    monkeypatch.setattr(review_flow, "enabled", lambda _settings: False)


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
async def test_team_claim_waits_for_a_task_that_waits_on_another(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    note, _plan = goal_tools(w, w.goal, w.row)
    assert not (await assign(w))[1]
    assert not (await assign(w, member="Bo", after=[1], on=assign_tools(w, arrival_n=2)))[1]
    await finish(w, (await runs(w))[0])  # task 1 is done, task 2 has not started: it is still open
    said, error = await note(kind="done_claim", text="All finished")
    assert error and "waits for other tasks" in said
    assert not await journal(w, w.goal, "done_claim")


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


@pytest.mark.postgres_only
async def test_designated_team_delivery_requires_live_claim_and_protected_steps(runner_env, tmp_path, monkeypatch):
    from dataclasses import replace

    w = await world(runner_env, tmp_path)
    assert not (await assign(w, OUT))[1]
    rule = {"step_id": "s3", "required_steps": ["s2"], "artifact_path": "tasks/1/out/kept-1-final.txt", "chat_id": "14"}
    w.env.settings._owner_sends_mode = "on"
    token = uuid.uuid4()
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(delivery_rule=rule))
        await s.execute(update(Intention).where(Intention.id == w.root.id).values(state="deciding", claim_token=token))
        await s.commit()
    _, plan = goal_tools(w, w.goal, w.row)
    assert not (await plan(steps=[{"text": "Prepare"}, {"text": "Check", "waits_for": ["s1"]}, {"text": "Send"},
                                 {"text": "Unrelated"}, {"text": "Later", "waits_for": ["s4"]}]))[1]
    for change in [{"id": "s1", "text": "Skip"}, {"id": "s2", "waits_for": []}, {"id": "s3", "status": "dropped"}]:
        assert (await plan(steps=[change]))[1]
    said, refused = await plan(steps=[{"id": "s3", "status": "closed", "evidence": [f"subtask:{w.root.source_id}"]}])
    assert refused and "Telegram receipt" in said
    assert "step_id=s3" in (await w.chain.turn_context(w.root.id)).block

    ctx = ExecutionContext(kind="continuation", authority="internal_only", intention_id=w.root.id,
                           root_intention_id=w.root.id, coordinator=True, claim_token=token)
    path = tmp_path / "intentions" / str(w.root.id) / rule["artifact_path"]
    args = {"file_path": str(path), "chat_id": "14", "step_id": "s3"}
    w.env.runner.set_team_delivery_check(w.chain.check_delivery)
    async def must_not_claim(*args, **kwargs):
        pytest.fail("designated deliveries may not consult the legacy send cache")
    monkeypatch.setattr(w.env.runner, "_open_for_call", must_not_claim)
    result = await w.env.runner._dispatch_with_ledger(
        ctx, "send_file", args, session_id="team", ledger=None, keys_this_turn=set(), dag_node_id=None,
        turn_number=1, is_background=True,
    )
    assert result.is_error and "prerequisite s1" in result.text
    active_plan = (await goal_row(w, w.goal)).plan
    for step in active_plan[:2]:
        step["status"] = "closed"
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(plan=active_plan))
        await s.commit()
    for change in [{"step_id": None}, {"step_id": "s5"}, {"chat_id": "15"}, {"cleanup": True},
                   {"file_path": str(path.with_name("other.txt"))},
                   {"file_path": str(tmp_path / "intentions" / str(uuid.uuid4()) / rule["artifact_path"])}]:
        with pytest.raises(DeliveryRefused):
            await w.chain.check_delivery(ctx, args | change)
    for stale in [replace(ctx, coordinator=False), replace(ctx, claim_token=uuid.uuid4())]:
        with pytest.raises(DeliveryRefused):
            await w.chain.check_delivery(stale, args)
    # Filesystem no-follow behavior is covered independently by the artifact-reader suite.
    monkeypatch.setattr(team_task, "copy_artifact", lambda name, workspace, limit, sink: "a" * 64)
    binding = await w.chain.check_delivery(ctx, args)
    assert not binding.replay_only and binding.producer_root_id == w.root.id and binding.path == rule["artifact_path"]
    await binding.authorize()
    active_plan[2]["status"] = "closed"
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(plan=active_plan))
        await s.commit()
    with pytest.raises(DeliveryRefused):
        await binding.authorize()
    assert (await w.chain.check_delivery(ctx, args)).replay_only


@pytest.mark.postgres_only
async def test_coordinator_dispatch_receipt_completes_goal(runner_env, tmp_path):
    from nous.api.telegram_tools import register_telegram_tools
    import hashlib
    from test_goal_telegram_delivery import provider

    w = await world(runner_env, tmp_path, telegram_chat_id="-123", telegram_bot_token="fixture")
    w.env.settings._owner_sends_mode = "on"
    assert not (await assign(w, OUT))[1]
    await finish(w, (await runs(w))[0])
    rule = {"step_id": "s1", "required_steps": [], "artifact_path": "tasks/1/out/kept-1-final.txt", "chat_id": "-123"}
    token = uuid.uuid4()
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(delivery_rule=rule))
        await s.execute(update(Intention).where(Intention.id == w.root.id).values(state="deciding", claim_token=token))
        await s.commit()
    _, plan = goal_tools(w, w.goal, w.row)
    assert not (await plan(steps=[{"text": "Deliver the final document"}]))[1]
    path = tmp_path / "intentions" / str(w.root.id) / rule["artifact_path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    media = b"media" * 3_360_000
    path.write_bytes(media)
    client = provider()
    ack = client.post.return_value

    async def receive(*args, files, **kwargs):
        # Replace the workspace file while the transport consumes its sealed private copy.
        path.write_bytes(b"replaced")
        stream = files["document"][1]
        assert hashlib.file_digest(stream, "sha256").digest() == hashlib.sha256(media).digest()
        return ack

    client.post.side_effect = receive
    register_telegram_tools(w.env.dispatcher, w.env.settings, client)
    w.env.runner.set_team_delivery_check(w.chain.check_delivery)
    ctx = ExecutionContext(
        kind="continuation",
        authority="internal_only",
        intention_id=w.root.id,
        root_intention_id=w.root.id,
        coordinator=True,
        claim_token=token,
    )
    args = {"file_path": str(path), "step_id": "s1"}
    assert w.env.runner.sends_to_owner(ctx, "send_file", args)
    result = await w.env.runner._dispatch_with_ledger(
        ctx,
        "send_file",
        args,
        owner_send=True,
        session_id="team",
        ledger=None,
        keys_this_turn=set(),
        dag_node_id=None,
        turn_number=1,
        is_background=True,
    )
    assert not result.is_error, result.text
    assert client.post.await_count == 1
    assert client.post.await_args.kwargs["files"]["document"][1].closed
    assert (await w.store.get(w.goal.id)).state == "done"
    await w.store.reconcile_deliveries()
    assert client.post.await_count == 1


@pytest.mark.postgres_only
async def test_confirming_a_recurring_team_goals_day_closes_the_session_and_keeps_the_goal(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(daily_at_minute=540))
        await s.commit()
    note, _plan = goal_tools(w, w.goal, w.row)
    assert not (await note(kind="done_claim", text="Today's report is sent"))[1]
    request = await _request(w)
    day = await w.store.confirm_done(w.goal.id, actor="owner")
    assert (day.state, day.pause_reason, day.finished_at) == ("active", None, None) and day.next_wake_at
    async with w.db.session() as s:
        closed = await s.get(GoalSession, w.row.id)
        assert closed.ended_at and "confirmed the day" in closed.summary
        assert (await s.get(IntentionProposal, request)).state == "cancelled"
    assert (await journal(w, w.goal, "state"))[-1].text.startswith("Day ")


@pytest.mark.postgres_only
async def test_a_confirmed_day_starts_the_next_days_session_once(runner_env, tmp_path):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from nous.goals import pacing

    w = await world(runner_env, tmp_path, goals_pacing_enabled=True, goals_timezone="America/New_York")
    midnight = pacing.day_start(datetime.now(UTC), pacing.zone(w.env.settings))
    async with w.db.session() as s:  # day 1's session started yesterday; the goal's time, 00:00, has come today
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(daily_at_minute=0))
        await s.execute(
            update(GoalSession).where(GoalSession.id == w.row.id).values(started_at=midnight - timedelta(hours=2))
        )
        await s.commit()
    note, _plan = goal_tools(w, w.goal, w.row)
    assert not (await note(kind="done_claim", text="Yesterday's report is sent"))[1]
    await w.store.confirm_done(w.goal.id, actor="owner")
    await w.driver.tick()
    sessions = await w.store.sessions(w.goal.id)
    assert len(sessions) == 2 and sessions[-1].ended_at is None
    await w.driver.tick()
    assert len(await w.store.sessions(w.goal.id)) == 2  # one session a day


@pytest.mark.postgres_only
async def test_a_recurring_team_goal_delivers_once_each_day(runner_env, tmp_path, monkeypatch):  # noqa: F811
    import hashlib
    from dataclasses import replace

    from test_goal_telegram_delivery import provider, send

    from nous.api import telegram_delivery
    from nous.goals import chain

    w = await world(runner_env, tmp_path, telegram_chat_id="-123")
    w.env.settings._owner_sends_mode = "on"
    rule = {"step_id": "s1", "required_steps": [], "artifact_path": "tasks/1/out/kept-1-final.txt", "chat_id": "-123"}
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(delivery_rule=rule, daily_at_minute=540))
        await s.commit()
    _, plan = goal_tools(w, w.goal, w.row)
    assert not (await plan(steps=[{"text": "Send today's report"}]))[1]

    def copy(name, workspace, limit, sink=None):  # each day's session writes its own report
        data = f"report of {name.split('/')[1]}".encode()
        if sink is not None:
            sink.write(data)
        return hashlib.sha256(data).hexdigest()

    async def no_sources_check(*args):  # the artifact-source check has its own tests
        return None

    monkeypatch.setattr(team_task, "copy_artifact", copy)
    monkeypatch.setattr(chain, "check_artifact_sources", no_sources_check)
    client = provider()

    async def deliver(root_id, *, as_root=None):  # the file of root_id, sent by the coordinator of as_root
        session_root = as_root or root_id
        token = uuid.uuid4()
        async with w.db.session() as s:
            await s.execute(
                update(Intention).where(Intention.id == session_root).values(state="deciding", claim_token=token)
            )
            await s.commit()
        ctx = ExecutionContext(kind="continuation", authority="internal_only", intention_id=session_root,
                               root_intention_id=session_root, coordinator=True, claim_token=token)
        path = tmp_path / "intentions" / str(root_id) / rule["artifact_path"]
        binding = await w.chain.check_delivery(ctx, {"file_path": str(path), "step_id": "s1"})
        result, _ = await send(binding, client)
        assert not result.get("is_error"), result
        return binding

    def days():
        return [r.text for r in journal_rows if r.text.startswith("Day ")]

    day1 = await deliver(w.root.id)
    journal_rows = await journal(w, w.goal, "state")
    assert len(days()) == 1 and (await w.store.sessions(w.goal.id))[-1].ended_at
    goal = await w.store.get(w.goal.id)
    assert goal.state == "active" and goal.plan[0]["status"] == "open"  # the delivery step is open for day 2

    assert await w.driver.start_session(w.goal.id, trigger="run_now")
    root2 = (await w.store.sessions(w.goal.id))[-1].root_id
    with pytest.raises(DeliveryRefused, match="made today"):  # day 1's file is not day 2's delivery
        await deliver(w.root.id, as_root=root2)
    day2 = await deliver(root2)
    assert day2.sha256 != day1.sha256 and client.post.await_count == 2
    journal_rows = await journal(w, w.goal, "state")
    assert len(days()) == 2 and (await w.store.sessions(w.goal.id))[-1].ended_at
    assert (await w.store.get(w.goal.id)).state == "active"

    assert await telegram_delivery.claim(day2) == (None, 51)  # a second send of day 2's file replays its receipt
    with pytest.raises(telegram_delivery.DeliveryConflict):  # another file for day 2 is refused
        await telegram_delivery.claim(replace(day2, sha256="0" * 64))
    assert client.post.await_count == 2
