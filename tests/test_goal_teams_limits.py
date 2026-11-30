"""A team's chain is held to its goal's planning rounds and tokens, and not to the depth, spawn and stall limits of the
settings; every other chain, and every chain while the lookup is not bound, is held to the settings as before."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from f099_dashboard_support import put_arrivals, put_intention
from f099_support import env_factory, make_child, record, runner_env, use  # noqa: F401
from goals_support import active, first_result, reset_goal_report_channel, started  # noqa: F401
from sqlalchemy import func, select
from team_support import team_session, team_world
from test_goals_prompt import GOLDEN, LIMITS, _fixed_prompt

from nous.a2ui.builders.intention_cards import intention_active
from nous.brain import continuation
from nous.brain.continuation import ChainLimits, RootLimits
from nous.handlers.continuation_runner import ArrivalState, make_resolve_intention_executor
from nous.storage.models import IntentionArrival, Subtask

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
    assert limits.own == ChainLimits(turns=12, tokens=1_000_000)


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


@pytest.mark.postgres_only
async def test_a_session_before_its_goal_got_numbers_of_its_own_is_not_found(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    from nous.goals.team import chain_limits

    async with w.db.session() as s:
        assert set(await chain_limits(s, w.agent, [root.id, uuid.uuid4()])) == {root.id}
        assert await chain_limits(s, "another-agent", [root.id]) == {}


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


# ---- the words ---------------------------------------------------------------------------------------------------


def test_the_prompt_of_a_turn_without_a_team_is_byte_identical():
    assert _fixed_prompt(team=False) == GOLDEN


def test_the_prompt_of_a_coordinators_turn_names_its_own_budgets_and_its_members(monkeypatch):
    import test_goals_prompt

    monkeypatch.setattr(test_goals_prompt, "LIMITS", OWN)
    prompt = _fixed_prompt(team=True)
    assert "Planning rounds used 2 of 12; tokens 9000 of 1000000." in prompt
    assert "task_assign" in prompt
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
