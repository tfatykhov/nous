"""A team's chain is held to its goal's planning rounds and tokens, and not to the depth, spawn and stall limits of the
settings; every other chain, and every chain while the lookup is not bound, is held to the settings as before."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from f099_dashboard_support import put_arrivals, put_intention
from f099_support import CHAN, claim, commit_ask, env_factory, make_child, record, runner_env, use  # noqa: F401
from goals_support import active, first_result, reset_goal_report_channel, started  # noqa: F401
from sqlalchemy import func, select, update
from team_support import team_session, team_world
from test_goals_prompt import GOLDEN, LIMITS, _fixed_prompt

from nous.a2ui.builders.intention_cards import intention_active
from nous.brain import continuation
from nous.brain.continuation import ChainLimits, RootLimits
from nous.handlers.continuation_runner import ArrivalState, make_resolve_intention_executor
from nous.storage.models import (
    Goal,
    GoalJournal,
    GoalSession,
    Intention,
    IntentionArrival,
    ResultInbox,
    Subtask,
    TeamTask,
)

SMALL = {
    "continuation_max_turns_per_root": 3,
    "continuation_max_tokens_per_root": 2000,
    "continuation_stall_limit": 2,
    "continuation_max_depth": 2,
    "continuation_max_spawns_per_root": 2,
}
OWN = RootLimits(5, 30, 2, 9000, 3, False, None, ChainLimits(turns=12, tokens=1_000_000))


async def _past_every_setting(w, root) -> None:
    """The root's lineage is past the depth, spawn, stall, turn and token limits of ``SMALL``."""
    below = root
    for _ in range(4):
        below = await put_intention(w.env, parent=below)
    await put_arrivals(w.env, root, [{"progress": False, "tokens": (600, 100)}] * 4)


async def _both(w, root_id) -> RootLimits:
    async with w.db.session() as s:
        one = await continuation.root_limits(s, w.agent, root_id, settings=w.env.settings)
        many = await continuation.root_limits_many(s, w.agent, [root_id], settings=w.env.settings)
    assert many == {root_id: one}
    return one


@pytest.mark.postgres_only
async def test_a_teams_chain_is_held_to_its_goals_rounds_and_tokens(runner_env):  # noqa: F811
    w = await team_world(runner_env, **SMALL)
    goal, root, _row = await team_session(w)
    await _past_every_setting(w, root)
    limits = await _both(w, root.id)
    assert (limits.depth, limits.spawns, limits.turns, limits.tokens, limits.stalls) == (4, 4, 4, 2800, 2)
    assert limits.escalate is None and limits.spawn_blocked is False
    assert limits.own == ChainLimits(turns=12, tokens=2_000_000)


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("values", "escalate"),
    [
        ({"planning_rounds": 4}, "budget_turns"),
        ({"planning_rounds": 5}, None),
        ({"session_budget": 100_000}, None),
    ],
)
async def test_the_goals_own_numbers_are_read(runner_env, values, escalate):  # noqa: F811
    from goals_support import set_goal

    w = await team_world(runner_env, **SMALL)
    goal, root, _row = await team_session(w)
    await _past_every_setting(w, root)
    await set_goal(w, goal, **values)
    assert (await _both(w, root.id)).escalate == escalate


@pytest.mark.postgres_only
async def test_a_spent_session_budget_ends_the_chain(runner_env):  # noqa: F811
    from goals_support import set_goal

    w = await team_world(runner_env, **SMALL)
    goal, root, _row = await team_session(w)
    await set_goal(w, goal, session_budget=100_000)
    await put_arrivals(w.env, root, [{"progress": True, "tokens": (90_000, 10_000)}])
    assert (await _both(w, root.id)).escalate == "budget_tokens"


@pytest.mark.postgres_only
@pytest.mark.parametrize("case", ["no_team", "not_bound"])
async def test_every_other_chain_is_held_to_the_settings(runner_env, case):  # noqa: F811
    w = await team_world(runner_env, **SMALL)
    goal = await active(w, team=case == "not_bound")
    root, _row = await started(w, goal)
    if case == "not_bound":
        continuation.set_chain_limits(None)
    await _past_every_setting(w, root)
    limits = await _both(w, root.id)
    assert limits.escalate == "budget_turns" and limits.spawn_blocked is True and limits.own is None
    assert "own" not in continuation.limits_view(limits)
    assert set(continuation.limits_view(limits)) == {
        "depth", "spawns", "turns", "tokens", "stalls", "spawn_blocked", "escalate"
    }  # fmt: skip


def _resolve(decision: str, *, progress: bool = False) -> dict:
    return use("resolve_intention", decision=decision, note="Next.", progress=progress, confidence=0.8)


@pytest.mark.postgres_only
async def test_a_teams_chain_goes_on_past_the_settings_and_its_last_result_reaches_a_turn(runner_env):  # noqa: F811
    """Five rounds, each one level deeper than the last, over a depth limit of 2 and a spawn limit of 2; then two
    rounds that only wait for a sibling that still runs, over a stall limit of 2; then the last result."""
    w = await team_world(runner_env, **SMALL)
    _goal, root, _row = await team_session(w)
    children = []

    async def gives_out(kwargs):
        children.append(await make_child(w.env, children[-1] if children else root))
        return [_resolve("continue", progress=True)]

    async def gives_out_three(kwargs):
        parent = children[-1]
        children.extend([await make_child(w.env, parent) for _ in range(3)])
        return [_resolve("continue", progress=True)]

    wait = [_resolve("continue")]
    w.model._steps = [gives_out] * 4 + [gives_out_three, wait, wait, [_resolve("drop")]]
    w.env.settings.continuation_stall_limit = 2
    await first_result(w, root)
    for n in range(8):
        done = await w.cont.run_arrival(root.id)
        assert done is not None and done.n == n + 1
        if n < 4:
            await finish(w, children[-1])
        elif n < 7:
            await finish(w, children[-3:][n - 4])
    async with w.db.session() as s:
        rows = (
            await s.execute(
                select(IntentionArrival.decision, IntentionArrival.gate_reason)
                .where(IntentionArrival.root_id == root.id)
                .order_by(IntentionArrival.n)
            )
        ).all()
    assert [tuple(row) for row in rows] == [("continue", None)] * 7 + [("drop", None)]


async def finish(w, child) -> None:
    await w.env.heart.subtasks.complete(uuid.UUID(child.source_id), "done", final_outcome="completed")
    await record(w.env, child)


@pytest.mark.postgres_only
async def test_the_planning_rounds_end_the_chain_with_a_report(runner_env):  # noqa: F811
    from goals_support import set_goal

    w = await team_world(runner_env)
    goal, root, _row = await team_session(w)
    await set_goal(w, goal, planning_rounds=2)
    await put_arrivals(w.env, root, [{"progress": True}, {"progress": True}])
    await first_result(w, root)
    done = await w.cont.run_arrival(root.id)
    async with w.db.session() as s:
        row = (await s.execute(select(IntentionArrival).where(IntentionArrival.id == done.arrival_id))).scalar_one()
        assert await s.scalar(select(func.count()).select_from(Subtask).where(Subtask.agent_id == w.agent)) == 1
    assert row.gate_reason == "budget_turns" and w.model.calls == []


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("spent", "low", "high", "reason"),
    [
        ([(90_000, 60_000)], {"session_budget": 100_000}, {"session_budget": 4_000_000}, "budget_tokens"),
        ([(0, 0)] * 3, {"planning_rounds": 2}, {"planning_rounds": 20}, "budget_turns"),
    ],
)
async def test_the_owners_change_of_a_limit_reaches_the_open_session(runner_env, spent, low, high, reason):  # noqa: F811
    """Lowered below what the session has used, the next arrival is stopped without a model call; raised again before
    one comes, the session goes on."""
    w = await team_world(runner_env)
    goal, root, row = await team_session(w)
    await put_arrivals(w.env, root, [{"progress": True, "tokens": tokens} for tokens in spent])
    assert (await _both(w, root.id)).escalate is None
    await w.store.change_sessions(goal.id, changes=low, actor="owner")
    assert (await _both(w, root.id)).escalate == reason
    await w.store.change_sessions(goal.id, changes=high, actor="owner")
    limits = await _both(w, root.id)
    assert limits.escalate is None
    assert limits.own == ChainLimits(**{"turns": 12, "tokens": 2_000_000} | _own(high))
    await w.store.change_sessions(goal.id, changes=low, actor="owner")
    await first_result(w, root)
    done = await w.cont.run_arrival(root.id)
    await w.driver.tick()  # closes a session whose chain has ended
    async with w.db.session() as s:
        arrival = await s.get(IntentionArrival, done.arrival_id)
        session = await s.get(GoalSession, row.id)
    assert arrival.gate_reason == reason and w.model.calls == []
    assert session.ended_at is not None


def _own(changes: dict) -> dict:
    names = {"planning_rounds": "turns", "session_budget": "tokens"}
    return {names[key]: value for key, value in changes.items()}


# ---- the words ---------------------------------------------------------------------------------------------------


def test_the_prompt_of_a_turn_without_a_team_is_byte_identical():
    assert _fixed_prompt(team=False) == GOLDEN


def test_the_prompt_of_a_coordinators_turn_names_its_own_budgets_and_its_members(monkeypatch):
    import test_goals_prompt

    monkeypatch.setattr(test_goals_prompt, "LIMITS", OWN)
    prompt = _fixed_prompt(team=True)
    assert "This is planning round 3 of 12; tokens 9000 of 1000000." in prompt
    assert "task_assign" in prompt
    assert "preferring a built-in one, or give it tools yourself" in prompt
    assert "the second joined to the first with after" in prompt
    assert "ask the owner only before destroying data, spending money or sending anything to anyone but" in prompt
    for word in ("spawn_task", "dag_create", "Depth 5", "spawn the work", "then spawn"):
        assert word not in prompt
    assert LIMITS.own is None


async def test_a_continue_with_nothing_running_is_told_to_give_work_to_a_member():
    async def limits():
        return OWN

    async def nothing():
        return False

    async def text_of(**kw):
        resolve = make_resolve_intention_executor(ArrivalState(), limits_of=limits, open_work_of=nothing, **kw)
        return (await resolve(decision="continue", note="n", progress=False, confidence=0.5))[0]

    assert "task_assign" in await text_of(team=True) and "spawn_task" not in await text_of(team=True)
    assert "spawn the next step first (spawn_task or dag_create), then continue;" in await text_of()


def test_the_active_card_shows_a_teams_own_budgets():
    def meta(limits) -> str:
        root = SimpleNamespace(
            id=str(uuid.uuid4()),
        )
        view = {
            "id": root.id,
            "short_id": "abcd1234",
            "intent": "i",
            "state": "deciding",
            "open_rows": 1,
            "limits": limits,
            "arrivals": [],
            "awaiting": [],
        }
        maxima = {"depth": 3, "spawns": 12, "turns": 8, "tokens": 400_000}
        built = intention_active({"roots": [view], "reports": {}, "maxima": maxima, "more": False})
        return str(built.components)

    own = meta(continuation.limits_view(OWN))
    assert "depth 5 · spawns 30 · turns 2/12 · tokens 9000/1000000" in own
    plain = meta(continuation.limits_view(LIMITS))
    assert "depth 1/3 · spawns 2/12 · turns 1/8 · tokens 5000/400000" in plain


# ---- an owner's answer to a session with no room left (G-0017, 2026-12-09) ------------------------------------
# Prod: session 2 gave out 8 of its 8 tasks, asked the owner and waited; the answer "Team fixed. Retry" woke the same
# session, whose task_assign was refused ("8 of 8 tasks ... given out"), and it closed with a report that reached no
# one. A manual run-now then started session 3 with fresh limits.

ANSWER = "Team fixed. Retry"


async def _asked(w, *, given: int, per_session: int = 2, pause=False):
    """A team's session that gave out ``given`` tasks of ``per_session`` and asked the owner, with the goal driver bound
    to the runner as main.py binds it: the goal, the root, the session row and the question's id."""
    from goals_support import set_goal
    from team_support import team_task

    goal, root, row = await team_session(w)
    await set_goal(w, goal, tasks_per_session=per_session)
    async with w.db.session() as s:
        s.add_all([team_task(w, goal, row, None, n, not_started="found") for n in range(1, given + 1)])
        await s.commit()
    await first_result(w, root)
    if pause:
        await w.store.pause(goal.id, actor="owner")
    asked = await commit_ask(w.env, await claim(w.env, root.id), "The team is down. Retry once it is fixed?")
    w.cont.set_goals(w.driver)
    async with w.db.session() as s:
        question_id = await s.scalar(
            select(ResultInbox.source_id).where(
                ResultInbox.arrival_id == asked.arrival_id, ResultInbox.msg_type == continuation.MSG_QUESTION
            )
        )
    return goal, root, row, question_id


async def _rows(w, model, *where, order=None):
    async with w.db.session() as s:
        query = select(model).where(model.agent_id == w.agent, *where)
        return list((await s.execute(query.order_by(order) if order is not None else query)).scalars())


@pytest.mark.postgres_only
async def test_an_answer_to_a_session_with_no_tasks_left_starts_a_fresh_one(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    goal, root, row, question_id = await _asked(w, given=2)
    recorded = await w.cont.answer_question(question_id, text=ANSWER, actor="dashboard")
    assert recorded.woke_arrival is False and w.model.calls == []
    sessions = await _rows(w, GoalSession, GoalSession.goal_id == goal.id, order=GoalSession.n)
    assert [(r.n, r.outcome, r.trigger) for r in sessions] == [(1, "asked", "timer"), (2, None, "run_now")]
    old_root = (await _rows(w, Intention, Intention.id == root.id))[0]
    assert old_root.root_cancelled_at is not None
    # The old chain never took a turn on the answer: its only arrival is the ask.
    assert len(await _rows(w, IntentionArrival, IntentionArrival.root_id == root.id)) == 1
    first = (await _rows(w, Subtask, Subtask.id == sessions[1].first_subtask_id))[0]
    assert ANSWER in first.task  # the fresh session's first task reads the answer in the journal
    # The question and the answer keep their own times (FIX 3), not the close's.
    question, answer = (
        (await _rows(w, ResultInbox, ResultInbox.source_id == question_id))[0],
        (await _rows(w, ResultInbox, ResultInbox.correlation_id == "owner-answer:dashboard"))[0],
    )
    journal = await _rows(w, GoalJournal, GoalJournal.goal_id == goal.id, order=GoalJournal.seq)
    by_kind = {j.kind: j for j in journal if j.kind in ("question", "answer")}
    assert by_kind["question"].created_at == question.created_at
    assert (by_kind["answer"].text, by_kind["answer"].created_at) == (ANSWER, answer.created_at)
    ending = [j for j in journal if j.kind == "state" and "fresh" in (j.evidence or [])]
    assert len(ending) == 1 and "no room left for the owner's answer" in ending[0].text
    assert (await _rows(w, Goal, Goal.id == goal.id))[0].state == "active"  # the cancel was not the owner's
    # Nothing is pushed for this close, and a second answer is refused: the old chain has ended.
    assert [r.title for r in await _rows(w, ResultInbox, ResultInbox.channel == CHAN) if "stopped" in r.title] == []
    with pytest.raises(continuation.AnswerRefused):
        await w.cont.answer_question(question_id, text="again", actor="dashboard")


@pytest.mark.postgres_only
@pytest.mark.parametrize("limit", ["rounds", "tokens"])
async def test_an_answer_to_a_session_with_no_rounds_or_tokens_left_starts_a_fresh_one(runner_env, limit):  # noqa: F811
    from goals_support import set_goal

    w = await team_world(runner_env)
    goal, root, row, question_id = await _asked(w, given=1)
    if limit == "rounds":
        await set_goal(w, goal, planning_rounds=2)  # the ask was round 1: a task now would need the last one
    else:
        await put_arrivals(w.env, root, [{"n": 5, "tokens": (1_900_000, 0)}])
        # The day's and the goal's budgets leave room for a fresh session after what this one spent.
        await set_goal(w, goal, session_budget=2_000_000, day_budget=5_000_000, total_budget=10_000_000)
    await w.cont.answer_question(question_id, text=ANSWER, actor="dashboard")
    sessions = await _rows(w, GoalSession, GoalSession.goal_id == goal.id, order=GoalSession.n)
    assert [(r.n, r.trigger) for r in sessions] == [(1, "timer"), (2, "run_now")]


@pytest.mark.postgres_only
async def test_an_answer_to_a_session_with_room_left_wakes_it_as_before(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    goal, root, row, question_id = await _asked(w, given=1)
    recorded = await w.cont.answer_question(question_id, text=ANSWER, actor="dashboard")
    assert recorded.woke_arrival is True
    assert [r.n for r in await _rows(w, GoalSession, GoalSession.goal_id == goal.id)] == [1]
    assert (await _rows(w, Intention, Intention.id == root.id))[0].state == "result_ready"
    assert [j for j in await _rows(w, GoalJournal, GoalJournal.goal_id == goal.id) if j.kind == "answer"] == []


@pytest.mark.postgres_only
async def test_an_answer_to_a_chain_of_no_goal_wakes_it_as_before(runner_env):  # noqa: F811
    from f099_support import make_root

    w = await team_world(runner_env)
    w.cont.set_goals(w.driver)
    root = await make_root(w.env)
    await record(w.env, root)
    asked = await commit_ask(w.env, await claim(w.env, root.id), "Go on?")
    question_id = (await _rows(w, ResultInbox, ResultInbox.arrival_id == asked.arrival_id))[0].source_id
    recorded = await w.cont.answer_question(question_id, text="Yes.", actor="telegram:8080")
    assert recorded.woke_arrival is True
    assert (await _rows(w, Intention, Intention.id == root.id))[0].state == "result_ready"


@pytest.mark.postgres_only
async def test_an_answer_while_the_goal_is_paused_closes_the_spent_session_and_the_resume_starts_a_fresh_one(
    runner_env,  # noqa: F811
):
    """G-0017 exactly: the goal was paused (05:38) when the owner answered (13:38:49) and resumed it (13:38:53). The
    spent session is closed, the answer waits in the journal, the owner is told; the resume starts a fresh session at
    once, as the owner's run-now (not held by the day's sessions), with fresh limits, and it reads the answer."""
    from goals_support import set_goal

    w = await team_world(runner_env)
    goal, root, row, question_id = await _asked(w, given=2)
    await set_goal(w, goal, state="paused", pause_reason="owner", next_wake_at=None, sessions_per_day=1)
    recorded = await w.cont.answer_question(question_id, text=ANSWER, actor="dashboard")
    assert recorded.woke_arrival is False and w.model.calls == []
    sessions = await _rows(w, GoalSession, GoalSession.goal_id == goal.id)
    assert [(r.n, r.outcome) for r in sessions] == [(1, "asked")]
    assert len(await _rows(w, IntentionArrival, IntentionArrival.root_id == root.id)) == 1
    journal = await _rows(w, GoalJournal, GoalJournal.goal_id == goal.id, order=GoalJournal.seq)
    assert [j.text for j in journal if j.kind == "answer"] == [ANSWER]
    waits = [j for j in journal if j.kind == "state" and "The answer waits for the next session" in j.text]
    assert len(waits) == 1 and "2 of 2 tasks of this session are given out" in waits[0].text
    assert "the goal is not active" in waits[0].text and "when the goal is resumed" in waits[0].text
    told = [r for r in await _rows(w, ResultInbox, ResultInbox.channel == CHAN) if "waits for the next" in r.title]
    assert len(told) == 1 and told[0].push_after is not None
    assert await w.driver._owes_answer(goal.id) is True
    # The resume wakes the goal now; the next tick starts a fresh session as a run-now, although one session already
    # started today and sessions_per_day is 1.
    await w.store.resume(goal.id, actor="owner")
    await w.driver.tick()
    sessions = await _rows(w, GoalSession, GoalSession.goal_id == goal.id, order=GoalSession.n)
    assert [(r.n, r.trigger, r.ended_at is None) for r in sessions] == [(1, "timer", False), (2, "run_now", True)]
    first = (await _rows(w, Subtask, Subtask.id == sessions[1].first_subtask_id))[0]
    assert ANSWER in first.task
    assert await w.driver._owes_answer(goal.id) is False  # owed to the first session that starts, and no other
    async with w.db.session() as s:  # fresh limits: no task of the new session is given out
        assert await s.scalar(select(func.count()).where(TeamTask.session_id == sessions[1].id)) == 0
    # The spent session's close was not a blocked one: nothing else was pushed.
    assert [r for r in await _rows(w, ResultInbox, ResultInbox.channel == CHAN) if r.title.endswith("stopped")] == []
    # One more tick starts nothing more: the session is open, and the owed start is spent.
    await w.driver.tick()
    assert len(await _rows(w, GoalSession, GoalSession.goal_id == goal.id)) == 2


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("arrivals", "close_reason", "expired", "stepped", "words"),
    [
        ([{"gate_reason": "budget_turns"}], "resolved", False, False, "planning rounds are used up"),
        ([{}, {"outcome": "failed_report"}], "failed_report", False, False, "its last turn failed"),
        # A step closed, then the last turn failed: the reason the chain ended decides.
        ([{}, {"outcome": "failed_report"}], "failed_report", False, True, "its last turn failed"),
        ([{}], "resolved", False, False, None),  # a normal close: the journal only
        ([{}], "resolved", False, True, None),  # a step closed, and a normal close
        ([{"gate_reason": "expired"}], "resolved", False, False, None),  # an expiry: the journal only
        # A turn that failed and was worked around, then a report: the session's outcome is error, and not blocked.
        ([{"outcome": "failed_report"}, {}], "failed_report", False, False, None),
        # A limit stopped a turn, then the root expired: an expiry all the same.
        ([{"gate_reason": "budget_turns"}], "resolved", True, False, None),
    ],
)
async def test_a_close_that_could_not_go_on_is_pushed_once_and_a_normal_one_is_not(
    runner_env,  # noqa: F811
    arrivals,
    close_reason,
    expired,
    stepped,
    words,
):
    w = await team_world(runner_env)
    goal, root, row = await team_session(w)
    if stepped:
        await _close_a_step(w, goal, row)
    await put_arrivals(w.env, root, [{"decision": "report", **spec} for spec in arrivals])
    async with w.db.session() as s:
        await continuation.insert_report(
            s,
            w.agent,
            kind=continuation.MSG_REPORT,
            title="Update",
            body="Where things stand.",
            channel=CHAN,
            intention_id=root.id,
            root_id=root.id,
        )
        await s.commit()
    await w.env.heart.subtasks.complete(uuid.UUID(root.source_id), "done", final_outcome="completed")
    async with w.db.session() as s:
        marker = {"root_expired_at": func.now()} if expired else {}
        await s.execute(
            update(Intention).where(Intention.id == root.id).values(state="closed", close_reason=close_reason, **marker)
        )
        await s.commit()
    await w.driver.tick()
    await w.driver.tick()
    assert (await _rows(w, GoalSession, GoalSession.id == row.id))[0].ended_at is not None
    stopped = [r for r in await _rows(w, ResultInbox, ResultInbox.channel == CHAN) if r.title.endswith("stopped")]
    assert len(stopped) == (words is not None)
    if words is not None:
        assert words in stopped[0].body and "Its last report:\nWhere things stand." in stopped[0].body


async def _stopped_messages(w) -> list[ResultInbox]:
    return [r for r in await _rows(w, ResultInbox, ResultInbox.channel == CHAN) if r.title.endswith("stopped")]


@pytest.mark.postgres_only
async def test_the_owners_stop_is_never_pushed_as_a_blocked_close_even_after_a_limit(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    goal, root, row = await team_session(w)
    await put_arrivals(w.env, root, [{"decision": "report", "gate_reason": "budget_turns"}])
    await w.store.stop(goal.id, actor="owner")
    await w.driver.tick()
    assert (await _rows(w, GoalSession, GoalSession.id == row.id))[0].ended_at is not None
    assert await _stopped_messages(w) == []


async def _close_a_step(w, goal: Goal, row: GoalSession) -> None:
    from goals_support import set_goal

    step = {"id": "s1", "text": "List the notes", "status": "closed", "closed_session": row.n, "evidence": ["x"]}
    await set_goal(w, goal, plan=[step])


@pytest.mark.postgres_only
@pytest.mark.parametrize("stepped", [False, True])
async def test_a_chain_ended_for_a_stuck_task_is_pushed_once(runner_env, stepped):  # noqa: F811
    w = await team_world(runner_env)
    goal, root, row = await team_session(w)
    if stepped:  # a step closed before a later task got stuck: pushed all the same
        await _close_a_step(w, goal, row)
    assert await w.driver._end_chain(row, "stuck")
    await w.driver.tick()
    (told,) = await _stopped_messages(w)
    assert "a task of its chain ran past its time limit" in told.body
    assert (await _rows(w, GoalSession, GoalSession.id == row.id))[0].steps_closed == int(stepped)


@pytest.mark.postgres_only
async def test_an_answer_held_by_a_limit_on_an_active_goal_wakes_it_now_for_its_owed_start(runner_env):  # noqa: F811
    """Another goal's session is open and only one may run at once: the spent session is closed, the answer waits, the
    goal is woken now; once the other session has closed, the next tick starts the fresh session as a run-now."""
    w = await team_world(runner_env)
    goal, root, row, question_id = await _asked(w, given=2)
    other = await active(w, title="Sort the photos")
    _other_root, other_row = await started(w, other)
    w.env.settings.goals_max_active_sessions = 1
    await w.cont.answer_question(question_id, text=ANSWER, actor="dashboard")
    assert [r.n for r in await _rows(w, GoalSession, GoalSession.goal_id == goal.id)] == [1]
    journal = await _rows(w, GoalJournal, GoalJournal.goal_id == goal.id)
    (waits,) = [j for j in journal if "The answer waits for the next session" in j.text]
    assert "the most goal sessions allowed at once are open" in waits.text and "as soon as it may" in waits.text
    async with w.db.session() as s:
        due = await s.scalar(select(Goal.next_wake_at <= func.clock_timestamp()).where(Goal.id == goal.id))
    assert due is True
    async with w.db.session() as s:
        await s.execute(
            update(GoalSession).where(GoalSession.id == other_row.id).values(ended_at=func.now(), outcome="interrupted")
        )
        await s.commit()
    await w.driver.tick()
    sessions = await _rows(w, GoalSession, GoalSession.goal_id == goal.id, order=GoalSession.n)
    assert [(r.n, r.trigger) for r in sessions] == [(1, "timer"), (2, "run_now")]


@pytest.mark.postgres_only
@pytest.mark.parametrize("fails", ["_close", "_start_session"])
async def test_a_failure_after_the_answers_commit_leaves_the_fresh_session_due_at_once(
    runner_env,  # noqa: F811
    monkeypatch,
    fails,
):
    """The answer is recorded and the old chain ended when the close or the start raises: the answer is not refused,
    and the goal is due now (not two intervals later), so the next ticks close the session and start the run-now."""
    w = await team_world(runner_env)
    goal, root, row, question_id = await _asked(w, given=2)
    real = getattr(w.driver, fails)

    async def once(*args, **kwargs):
        monkeypatch.setattr(w.driver, fails, real)
        raise RuntimeError("boom")

    monkeypatch.setattr(w.driver, fails, once)
    recorded = await w.cont.answer_question(question_id, text=ANSWER, actor="dashboard")
    assert recorded.woke_arrival is False
    await w.driver.tick()
    await w.driver.tick()
    sessions = await _rows(w, GoalSession, GoalSession.goal_id == goal.id, order=GoalSession.n)
    assert [(r.n, r.trigger, r.ended_at is None) for r in sessions] == [(1, "timer", False), (2, "run_now", True)]
    first = (await _rows(w, Subtask, Subtask.id == sessions[1].first_subtask_id))[0]
    assert ANSWER in first.task


@pytest.mark.postgres_only
async def test_a_refused_cancel_records_the_answer_as_before(runner_env, monkeypatch):  # noqa: F811
    """When the store refuses the old chain's cancel (nothing of it was left to end), the answer is recorded as any
    other and wakes the chain: never lost, never an error, no ending row, the session left open."""
    w = await team_world(runner_env)
    goal, root, row, question_id = await _asked(w, given=2)

    async def refuse(*args, **kwargs):
        raise continuation.CancelRefused(continuation.REFUSE_FINISHED)

    monkeypatch.setattr(continuation, "cancel_root", refuse)
    recorded = await w.cont.answer_question(question_id, text=ANSWER, actor="dashboard")
    assert recorded.woke_arrival is True
    assert len(await _rows(w, ResultInbox, ResultInbox.correlation_id == "owner-answer:dashboard")) == 1
    journal = await _rows(w, GoalJournal, GoalJournal.goal_id == goal.id)
    assert [j for j in journal if "fresh" in (j.evidence or [])] == []
    assert (await _rows(w, GoalSession, GoalSession.id == row.id))[0].ended_at is None


@pytest.mark.postgres_only
async def test_an_answer_takes_the_session_and_goal_before_the_root_so_a_task_start_cannot_deadlock_with_it(
    runner_env,  # noqa: F811
):
    """A task's start (``TeamTools._start``) holds the session and the goal FOR UPDATE, then takes the root. The
    answer took the root first (``record_answer``) and the goal's key at its commit (the journal row), so the two
    waited on each other and Postgres aborted one; it now takes the session and the goal first, and waits."""
    w = await team_world(runner_env)
    goal, root, row, question_id = await _asked(w, given=2)
    async with w.db.session() as start:
        for model, key in ((GoalSession, row.id), (Goal, goal.id)):
            await start.execute(select(model).where(model.id == key).with_for_update())
        late = asyncio.create_task(w.cont.answer_question(question_id, text=ANSWER, actor="dashboard"))
        await asyncio.sleep(2)  # past the deadlock timeout (1 s): the answer waits on the session row, not the root
        assert not late.done()
        await continuation._lock_root(start, w.agent, root.id)
        await start.commit()
    recorded = await asyncio.wait_for(late, 60)
    assert recorded.woke_arrival is False
    sessions = await _rows(w, GoalSession, GoalSession.goal_id == goal.id, order=GoalSession.n)
    assert [(r.n, r.trigger) for r in sessions] == [(1, "timer"), (2, "run_now")]


async def _question(w, goal):
    from nous.goals.awaiting import waiting_items

    async with w.db.session() as s:
        current = await s.get(Goal, goal.id)
        now = await s.scalar(select(func.now()))
        items = await waiting_items(s, w.agent, current, settings=w.env.settings, now=now)
        return items["questions"][0]


@pytest.mark.postgres_only
@pytest.mark.parametrize("given", [0, 2])
async def test_answer_and_resume_uses_the_pause_shown_and_wakes_the_right_session(runner_env, given):  # noqa: F811
    w = await team_world(runner_env)
    goal, root, row, qid = await _asked(w, given=given, pause=True)
    pause = uuid.UUID((await _question(w, goal))["resume_pause"])
    from test_f099_phase2d_routes import _app, _call

    app = _app(w.env, w.cont)
    path = f"/intentions/questions/{qid}/answer"
    bad = await _call(app, "POST", path, json={"text": ANSWER, "resume_pause": True})
    assert bad.status_code == 400
    result = await _call(app, "POST", path, json={"text": ANSWER, "actor": "dashboard", "resume_pause": str(pause)})
    assert result.status_code == 200, result.text
    assert result.json()["resumed"] and result.json()["woke"] == (given == 0)
    assert (await _rows(w, Goal, Goal.id == goal.id))[0].state == "active"
    sessions = await _rows(w, GoalSession, GoalSession.goal_id == goal.id, order=GoalSession.n)
    assert len(sessions) == (2 if given else 1)
    assert sessions[-1].ended_at is None
    if given:
        first = (await _rows(w, Subtask, Subtask.id == sessions[-1].first_subtask_id))[0]
        assert ANSWER in first.task
    with pytest.raises(continuation.AnswerRefused):
        await w.cont.answer_question(qid, text=ANSWER, actor="dashboard", resume_pause=pause)


@pytest.mark.postgres_only
@pytest.mark.parametrize("change", ["plain", "again", "stop", "other"])
async def test_only_an_explicit_answer_to_the_current_pause_can_resume(runner_env, change):  # noqa: F811
    w = await team_world(runner_env)
    goal, root, row, qid = await _asked(w, given=0, pause=True)
    pause = uuid.UUID((await _question(w, goal))["resume_pause"])
    if change == "again":
        await w.store.resume(goal.id, actor="owner")
        await w.store.pause(goal.id, actor="owner")
    elif change == "stop":
        await w.store.stop(goal.id, actor="owner")
    elif change == "other":
        pause = uuid.uuid4()
    else:
        pause = None
    if change in ("again", "stop"):
        assert "resume_pause" not in await _question(w, goal)
    recorded = await w.cont.answer_question(qid, text=ANSWER, actor="dashboard", resume_pause=pause)
    assert not recorded.resumed
    current = (await _rows(w, Goal, Goal.id == goal.id))[0]
    assert current.state == "paused" and current.pause_reason == "owner"
    assert (current.pending_request == "stop") == (change == "stop")


@pytest.mark.postgres_only
async def test_an_independent_result_wakes_the_lead_while_the_question_still_waits(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    goal, root, row = await team_session(w)
    await first_result(w, root)
    turn = await claim(w.env, root.id)
    other = await make_child(w.env, root)
    await commit_ask(w.env, turn, "Which year should the chart cover?")
    await record(w.env, other, body="The totals are ready.")
    next_turn = await claim(w.env, root.id)
    assert [i.id for i in next_turn.intentions] == [other.id]
    assert (await _question(w, goal))["text"] == "Which year should the chart cover?"
