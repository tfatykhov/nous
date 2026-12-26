"""The cost summary a goal gets when it ends (``nous.goals.cost``): each model call once, in its role, from the
model-call log; dollars only at the owner's prices; a file outside every reviewed candidate, whose failure is
harmless."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from test_team_review_ready import reviews
from test_team_review_runs import answer, ready, turns

from nous.goals import cost, review_flow
from nous.storage.models import Goal, GoalReviewCycle, ModelCallLog, TeamTask

pytestmark = pytest.mark.postgres_only

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


def call(w, *, model: str = OPUS, n: int = 1, **where) -> ModelCallLog:
    """A logged call: 100 uncached, 10 written to the cache, 1,000 read from it, 50 out, ``n`` times."""
    return ModelCallLog(
        agent_id=w.agent,
        purpose="test",
        label_source="explicit",
        call_kind="messages",
        status="ok",
        model=model,
        call_count=n,
        input_uncached=100 * n,
        cache_write=10 * n,
        cache_read=1000 * n,
        output_tokens=50 * n,
        **where,
    )


async def logged(w) -> None:
    """One call of each role, one call that matches two roles, and one of another session."""
    r1 = (await turns(w))[0]  # the reviewer's first run
    async with w.db.session() as s:
        build = await s.scalar(select(TeamTask).where(TeamTask.goal_id == w.goal.id, TeamTask.purpose == "build"))
        s.add_all(
            [
                call(w, subtask_id=r1.run_id),  # the reviewer
                call(w, subtask_id=r1.run_id, session_id=f"intent-{w.root.id}"),  # the reviewer's run, once
                call(w, model=SONNET, n=2, subtask_id=build.run_id),  # a builder
                call(w, session_id=f"intent-{w.root.id}"),  # the lead's turns
                call(w, session_id=f"intent-{uuid.uuid4()}"),  # another chain's: not this goal's
                call(w, subtask_id=uuid.uuid4()),  # a run of no task of this goal
            ]
        )
        await s.commit()


async def test_each_call_counts_once_in_its_role_with_its_cache_reads(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await logged(w)
    async with w.db.session() as s:
        lines = await cost.goal_lines(s, w.agent, w.goal.id)
    got = {(line.role, line.model): line for line in lines}
    assert set(got) == {("reviewer", OPUS), ("builders", SONNET), ("coordinator", OPUS)}
    assert (got["reviewer", OPUS].calls, got["reviewer", OPUS].cache_read) == (2, 2000)  # once each, not three
    assert (got["builders", SONNET].calls, got["builders", SONNET].uncached, got["builders", SONNET].output) == (
        2,
        200,
        100,
    )
    assert got["coordinator", OPUS].cache_write == 10


async def test_dollars_only_at_the_owners_prices(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    await logged(w)
    async with w.db.session() as s:
        lines = await cost.goal_lines(s, w.agent, w.goal.id)
        goal = await s.get(Goal, w.goal.id)
    now = datetime(2026, 12, 22, tzinfo=UTC)
    unknown = cost.render(goal, lines, {}, now)
    assert "| reviewer | 2 | 200 | 20 | 2,000 | 100 | price unknown |" in unknown
    assert "$" in unknown and "Not included" in unknown and "| critic | 0 | 0 | 0 | 0 | 0 | 0.00 |" in unknown
    w.env.settings.goal_cost_prices = "not JSON"
    assert cost.prices(w.env.settings) == {}
    w.env.settings.goal_cost_prices = json.dumps(
        {
            OPUS: {"input": 5, "cache_write": 6.25, "cache_read": 0.5, "output": 25},
            SONNET: {"input": 3, "cache_write": "free", "cache_read": 0.3, "output": 15},  # malformed: no price
        }
    )
    known = cost.render(goal, lines, cost.prices(w.env.settings), now)
    # 200 * 5 + 20 * 6.25 + 2000 * 0.5 + 100 * 25 = 4,625 dollars a million tokens
    assert "| reviewer | 2 | 200 | 20 | 2,000 | 100 | 0.00 |" in known  # $0.004625
    assert "| builders | 2 | 200 | 20 | 2,000 | 100 | price unknown |" in known
    assert "| **all** |" in known and "+ price unknown |" in known


async def test_the_summary_is_written_beside_the_goal_and_never_makes_a_pass_stale(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    assert await answer(w, {"verdict": "approve"}) == "started the critic, exchange 1"
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) == "pass"
    await logged(w)
    async with w.db.session() as s:
        s.add(call(w, subtask_id=(await turns(w))[1].run_id))  # the critic
        await s.commit()
    assert await cost.write_cost(w.db, w.env.settings, w.goal.id)
    path = cost.cost_path(w.env.settings.workspace_dir, w.goal.id)
    text = path.read_text()
    assert text.startswith("# Cost of goal") and "| reviewer | 2 |" in text and "| critic | 1 |" in text
    [row] = await reviews(w)
    async with w.db.session() as s:
        goal = await s.get(Goal, w.goal.id)
        cycle = await s.scalar(select(GoalReviewCycle).where(GoalReviewCycle.goal_id == w.goal.id))
        assert await review_flow.stale_reason(s, w.env.settings, row, goal, cycle) is None


async def test_a_summary_that_cannot_be_written_is_harmless(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    folder = cost.cost_path(w.env.settings.workspace_dir, w.goal.id).parent
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.write_text("a file where the goal's folder would be")
    assert await cost.write_cost(w.db, w.env.settings, w.goal.id) is False  # logged, never raised


async def test_an_ended_goal_gets_its_summary_until_it_settles(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    path = cost.cost_path(w.env.settings.workspace_dir, w.goal.id)
    assert await cost.write_ended(w.db, w.env.settings) == 0 and not path.exists()  # still active
    now = datetime.now(UTC)
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(state="done", finished_at=now))
        await s.commit()
    assert await cost.write_ended(w.db, w.env.settings) == 1 and path.exists()
    assert await cost.write_ended(w.db, w.env.settings) == 1  # within SETTLE: late calls still come in
    async with w.db.session() as s:
        ended = now - cost.SETTLE - timedelta(minutes=1)
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(finished_at=ended))
        await s.commit()
    assert await cost.write_ended(w.db, w.env.settings) == 0  # written after it settled: left alone
    async with w.db.session() as s:
        ended = now - cost.WINDOW - timedelta(minutes=1)
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(finished_at=ended))
        await s.commit()
    path.unlink()
    assert await cost.write_ended(w.db, w.env.settings) == 0  # past the window: never again


async def test_missing_cache_counts_are_not_rendered_as_measured_zero(runner_env, tmp_path):  # noqa: F811
    w = await ready(runner_env, tmp_path)
    async with w.db.session() as s:
        row = call(w, model="desk/tiny", session_id=f"intent-{w.root.id}")
        row.cache_read = None
        row.cache_write = 0
        s.add(row)
        await s.flush()
        lines = await cost.goal_lines(s, w.agent, w.goal.id)
        goal = await s.get(Goal, w.goal.id)
    prices = {"desk/tiny": dict.fromkeys(cost.PRICE_KEYS, 1.0)}
    summary = cost.render(goal, lines, prices, datetime.now(UTC))
    assert "| coordinator, desk/tiny | 1 | 100 | 0 | Not reported | 50 | 0.00 |" in summary
