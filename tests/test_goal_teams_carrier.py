"""A decision turn of a team's session is a coordinator's, whatever happened to its goal, session or process since it
started; no other turn is one. With goals off at the server such a turn does not run."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from f099_support import env_factory, make_child, make_root, record, runner_env, use  # noqa: F401
from goals_support import active, first_result, reset_goal_report_channel, set_goal, started  # noqa: F401
from sqlalchemy import func, select, update
from team_support import team_session, team_world

from nous.api.execution_context import ExecutionContext
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.goals.chain import GoalChain
from nous.goals.grants import GoalToolGrants
from nous.handlers.continuation_runner import ContinuationRunner
from nous.storage.models import GoalSession, Intention, IntentionArrival, ResultInbox

pytestmark = pytest.mark.postgres_only

DROP = use("resolve_intention", decision="drop", note="Nothing more to do.", progress=False, confidence=0.9)
ASK = use("resolve_intention", decision="ask", note="Which folder?", progress=False, confidence=0.9)


def watch(w, monkeypatch) -> list[SimpleNamespace]:
    """The context and the model of every turn the runner is asked to run from now on."""
    seen: list[SimpleNamespace] = []
    real = w.env.runner.run_turn

    async def run_turn(*args, **kwargs):
        seen.append(SimpleNamespace(context=kwargs["context"], model=kwargs["model_override"]))
        return await real(*args, **kwargs)

    monkeypatch.setattr(w.env.runner, "run_turn", run_turn)
    return seen


def restart(w, *, bound: bool = True) -> None:
    """A new continuation runner on the same rows, as a start of the process builds one."""
    w.cont = ContinuationRunner(
        database=w.db,
        settings=w.env.settings,
        runner=w.env.runner,
        heart=w.env.heart,
        brain=w.env.brain,
        bus=w.env.bus,
        dispatcher=w.env.dispatcher,
    )
    if bound:
        w.cont.set_goal_turns(GoalChain(w.db, w.env.settings, w.store, heart=w.env.heart).turn_context)


async def _plain(w, goal, root, row):
    pass


async def _restarted(w, goal, root, row):
    restart(w)


async def _grants_not_read(w, goal, root, row):
    class Broken:
        def session(self):
            raise RuntimeError("no database")

    grants = GoalToolGrants(Broken(), w.env.settings)
    w.cont.set_goal_turns(GoalChain(w.db, w.env.settings, w.store, tool_grants=grants, heart=w.env.heart).turn_context)


async def _paused(w, goal, root, row):
    await set_goal(w, goal, state="paused", pause_reason="owner", next_wake_at=None)


async def _closed(w, goal, root, row):
    async with w.db.session() as s:
        closed = {"ended_at": func.clock_timestamp(), "outcome": "no_step"}
        await s.execute(update(GoalSession).where(GoalSession.id == row.id).values(**closed))
        await s.commit()


async def _switched_off(w, goal, root, row):
    w.env.settings._coordinator_mode = "off"
    w.env.settings._worker_options_mode = "off"


STATES = {
    "started": _plain,
    "restarted": _restarted,
    "grants_not_read": _grants_not_read,
    "paused": _paused,
    "closed_and_reopened": _closed,
    "teams_off": _switched_off,
}


@pytest.mark.parametrize("state", STATES)
async def test_a_decision_turn_of_a_teams_session_is_a_coordinators(runner_env, monkeypatch, state):  # noqa: F811
    w = await team_world(runner_env, [DROP])
    goal, root, row = await team_session(w)
    seen = watch(w, monkeypatch)
    await STATES[state](w, goal, root, row)
    await first_result(w, root)
    assert await w.cont.run_arrival(root.id) is not None
    [turn] = seen
    assert turn.context.coordinator is True and turn.context.kind == "continuation"
    assert turn.model == w.env.settings.model != w.env.settings.background_model


@pytest.mark.parametrize("lead", [None, "claude-lead"])
async def test_the_turn_after_the_owners_answer_is_a_coordinators(runner_env, monkeypatch, lead):  # noqa: F811
    from nous.llm.directory import Directory
    from nous.llm.jobs import Choice, Profile

    w = await team_world(runner_env, [ASK], [DROP])
    settings = w.env.settings
    expected = lead or settings.model
    d = Directory(settings, w.db)
    settings._model_providers = d
    if lead:
        choices = {"chat": Choice(model="claude-chat"), "team_lead": Choice(model=lead)}
        d.publish(1, Profile(choices=choices), {}, {})
    _goal, root, _row = await team_session(w)
    seen = watch(w, monkeypatch)
    choices = {"team_lead": Choice(model="claude-new"), "continuation": Choice(model="claude-other")}
    d.publish(2, Profile(choices=choices), {}, {})
    restart(w)
    await first_result(w, root)
    await w.cont.run_arrival(root.id)
    async with w.db.session() as s:
        asked = select(ResultInbox.source_id).where(ResultInbox.agent_id == w.agent, ResultInbox.msg_type == "QUESTION")
        question = (await s.execute(asked)).scalar_one()
    await w.cont.answer_question(question, text="The second one", actor="owner")
    await w.cont.run_arrival(root.id)
    assert [turn.context.coordinator for turn in seen] == [True, True]
    assert [turn.model for turn in seen] == [expected, expected]


async def test_a_turn_of_a_goal_without_a_team_and_of_other_work_is_not_a_coordinators(
    runner_env,  # noqa: F811
    monkeypatch,
):
    w = await team_world(runner_env, [DROP], [DROP])
    goal = await active(w)
    root, _row = await started(w, goal)
    other = await make_root(w.env)
    await first_result(w, root)
    await record(w.env, other)
    seen = watch(w, monkeypatch)
    await w.cont.run_arrival(root.id)
    await w.cont.run_arrival(other.id)
    assert [turn.context.coordinator for turn in seen] == [False, False]
    assert {turn.model for turn in seen} == {w.env.settings.background_model}


async def test_with_no_goal_lookup_bound_a_teams_turn_does_not_run_and_another_goals_does(
    runner_env,  # noqa: F811
    monkeypatch,
):
    w = await team_world(runner_env, [DROP])
    _goal, root, _row = await team_session(w)
    plain, _row = await started(w, await active(w, title="No team"))
    restart(w, bound=False)
    await first_result(w, root)
    await first_result(w, plain)
    seen = watch(w, monkeypatch)
    assert await w.cont.run_arrival(root.id) is None
    assert seen == []
    async with w.db.session() as s:
        kept = (await s.execute(select(Intention).where(Intention.id == root.id))).scalar_one()
        assert (kept.state, kept.attempts) == ("result_ready", 1)
        assert (await s.execute(select(IntentionArrival).where(IntentionArrival.root_id == root.id))).first() is None
    assert await w.cont.run_arrival(plain.id) is not None
    assert [turn.context.coordinator for turn in seen] == [False]


async def test_with_no_goal_lookup_bound_a_teams_result_is_judged_by_nothing(runner_env):  # noqa: F811
    """Past the settings' limits the gate would end another chain and send its result to the chat."""
    w = await team_world(runner_env, continuation_max_depth=1, continuation_max_turns_per_root=1)
    _goal, root, _row = await team_session(w)
    child = await make_child(w.env, root)
    restart(w, bound=False)
    await record(w.env, child, body="what the member wrote")
    for _ in range(2):
        assert await w.cont.run_arrival(root.id) is None
    async with w.db.session() as s:
        assert (await s.execute(select(IntentionArrival).where(IntentionArrival.root_id == root.id))).first() is None
        reports = select(ResultInbox).where(ResultInbox.agent_id == w.agent, ResultInbox.msg_type == "REPORT")
        assert (await s.execute(reports)).first() is None


async def test_with_no_goal_lookup_bound_other_work_runs_and_a_read_that_fails_is_a_failed_attempt(
    runner_env,  # noqa: F811
    monkeypatch,
):
    w = await team_world(runner_env, [DROP])
    restart(w, bound=False)
    other = await make_root(w.env)
    await record(w.env, other)

    async def broken(*_args):
        raise RuntimeError("no database")

    with monkeypatch.context() as patched:
        patched.setattr(ContinuationRunner, "_is_team_root", broken)
        assert await w.cont.run_arrival(other.id) is None and w.model.calls == []
    assert await w.cont.run_arrival(other.id) is not None


async def test_a_root_of_origin_goal_with_no_session_does_not_run(runner_env, monkeypatch):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    seen = watch(w, monkeypatch)

    async def nothing(root_id):
        return None

    w.cont.set_goal_turns(nothing)
    await first_result(w, root)
    assert await w.cont.run_arrival(root.id) is None
    assert seen == []


async def test_only_a_teams_root_is_read_as_one(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    plain, _row = await started(w, await active(w, title="No team"))
    other = await make_root(w.env)
    async with w.db.session() as s:
        assert [await w.cont._is_team_root(s, r.id) for r in (root, plain, other)] == [True, False, False]
        w.cont._agent_id = "another-agent"
        assert await w.cont._is_team_root(s, root.id) is False


def test_only_a_decision_turn_is_a_coordinators():
    assert ExecutionContext(kind="subtask").coordinator is False
    with pytest.raises(ValueError, match="coordinator"):
        ExecutionContext(kind="subtask", authority=AUTHORITY_INTERNAL, coordinator=True)
