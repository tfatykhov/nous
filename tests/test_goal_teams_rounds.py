"""A decision turn of a team's coordinator in which only waiting tasks started by themselves is not a planning round."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from f099_support import env_factory, record, runner_env, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from test_goal_teams_assign import PRIVATE, finish, rows as rows_of, runs, world
from test_goal_teams_ask import GO_ON, turn

from nous.brain import continuation
from nous.storage.models import Intention, IntentionArrival

pytestmark = pytest.mark.postgres_only

DONE = use("resolve_intention", decision="report", note="Both notes are read.", progress=True, confidence=0.8)


async def next_turn(w, run) -> None:
    """The run's result reaches the coordinator, whose next decision turn is run."""
    await finish(w, run)
    async with w.db.session() as s:
        child = (await s.execute(select(Intention).where(Intention.source_id == str(run.id)))).scalar_one()
    await record(w.env, child)
    async with w.db.session() as s:
        mine = (Intention.agent_id == w.agent, Intention.state == "result_ready")
        await s.execute(update(Intention).where(*mine).values(result_at=datetime.now(UTC) - timedelta(seconds=30)))
        await s.commit()
    assert await w.cont.run_arrival(w.root.id) is not None


async def counted(w) -> tuple[list[bool], int]:
    async with w.db.session() as s:
        planning = (
            await s.execute(
                select(IntentionArrival.planning)
                .where(IntentionArrival.agent_id == w.agent, IntentionArrival.root_id == w.root.id)
                .order_by(IntentionArrival.n)
            )
        ).scalars()
        limits = await continuation.root_limits(s, w.agent, w.root.id, settings=w.env.settings)
    return list(planning), limits.turns


async def test_a_turn_in_which_only_waiting_tasks_started_is_not_a_planning_round(runner_env, tmp_path):  # noqa: F811
    first = [use("task_assign", **{**PRIVATE, "member": "Ann"}), use("task_assign", **{**PRIVATE, "member": "Bo", "after": [1]})]
    w = await world(runner_env, tmp_path, first, [GO_ON], [GO_ON], [DONE])
    assert await turn(w) is not None
    assert await counted(w) == ([True], 1)
    await next_turn(w, (await runs(w))[0])  # task 2 starts by itself, nothing is given out
    assert [r.not_started for r in await rows_of(w)] == [None, None]
    assert await counted(w) == ([True, False], 1)
    await next_turn(w, (await runs(w))[1])  # a result with nothing started: a planning round, as before
    assert await counted(w) == ([True, False, True], 2)
