"""A team session's coordinator is woken as soon as the whole batch of results is in, not a debounce later. Anything
else (a pending sibling, a retry, a stale claim, a root that is not a team's) keeps the debounce. The session's first
result, which the harness writes and no model ran, never closes a plan step."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from f099_support import (
    age,
    claim,
    eligible,
    env_factory,  # noqa: F401
    make_child,
    make_root,
    record,
    runner_env,  # noqa: F401
    set_intention,
)
from goals_support import active, started
from team_support import team_session, team_world

from nous.brain import continuation
from nous.goals import evidence
from nous.handlers.subtask_executor import execute_hardened

pytestmark = pytest.mark.postgres_only

SLOW = {"debounce": 60, "max_wait": 600}


async def due_of(env, root_id):
    return dict(await eligible(env, debounce=60, max_wait=600)).get(root_id)


# ---- the claim ---------------------------------------------------------------------------------------------------


async def test_a_team_root_with_every_result_in_is_claimed_at_once(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    child = await make_child(w.env, root)
    await record(w.env, root)
    await record(w.env, child)
    assert await due_of(w.env, root.id) <= datetime.now(UTC)
    got = await claim(w.env, root.id, **SLOW)
    assert got is not None and {i.id for i in got.intentions} == {root.id, child.id}


async def test_a_pending_sibling_keeps_the_debounce(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    await make_child(w.env, root)  # still running
    await record(w.env, root)
    assert await due_of(w.env, root.id) > datetime.now(UTC) + timedelta(seconds=50)
    assert await claim(w.env, root.id, **SLOW) is None


async def test_a_spawn_between_the_scan_and_the_claim_keeps_the_debounce(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    await record(w.env, root)
    assert await due_of(w.env, root.id) <= datetime.now(UTC)  # the scan saw nothing pending
    await make_child(w.env, root)
    assert await claim(w.env, root.id, **SLOW) is None


async def test_the_final_sibling_arriving_during_a_turn_gets_exactly_one_follow_up_claim(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    first, last = await make_child(w.env, root), await make_child(w.env, root)
    await record(w.env, root)
    await record(w.env, first)
    assert await claim(w.env, root.id, **SLOW) is None  # the last sibling still runs
    await age(w.env, root.id, first.id, seconds=61)
    turn = await claim(w.env, root.id, **SLOW)
    assert {i.id for i in turn.intentions} == {root.id, first.id}
    await record(w.env, last)  # arrives while the turn decides
    assert await claim(w.env, root.id, **SLOW) is None  # one claim at a time
    async with w.env.db.session() as s:  # the turn's fenced commit closes what it was shown and delivers its rows
        done = await continuation.commit_arrival(
            s,
            w.env.agent,
            turn,
            resolution=continuation.Resolution("continue", "Waiting for the last member.", False, 0.8),
            outcome="resolved",
            settings=w.env.settings,
        )
        await s.commit()
    assert done is not None
    follow_up = await claim(w.env, root.id, **SLOW)
    assert follow_up is not None and [i.id for i in follow_up.intentions] == [last.id]
    assert [row.intention_id for row in follow_up.inbox_rows] == [last.id]  # the first turn's rows were delivered
    assert await claim(w.env, root.id, **SLOW) is None


@pytest.mark.parametrize("retried", ["root", "child"])
async def test_a_retry_keeps_the_debounce(runner_env, retried):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    child = await make_child(w.env, root)
    await record(w.env, root)
    await record(w.env, child)
    retry = root if retried == "root" else child  # one row of the batch is a retry: fresh rows do not pull it on
    await set_intention(w.env, retry.id, attempts=1)
    assert await due_of(w.env, root.id) > datetime.now(UTC) + timedelta(seconds=50)
    assert await claim(w.env, root.id, **SLOW) is None
    await age(w.env, root.id, child.id, seconds=61)
    assert await claim(w.env, root.id, **SLOW) is not None


async def test_a_stale_claim_released_for_a_retry_keeps_the_debounce(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, _row = await team_session(w)
    await record(w.env, root)
    assert await claim(w.env, root.id, **SLOW) is not None
    await set_intention(w.env, root.id, claimed_at=datetime.now(UTC) - timedelta(seconds=600))
    async with w.env.db.session() as s:
        released = await continuation.release_stale_claims(
            s, w.env.agent, lease_s=300, max_attempts=3, settings=w.env.settings
        )
        await s.commit()
    assert released == [root.id]
    assert await due_of(w.env, root.id) > datetime.now(UTC) + timedelta(seconds=50)
    assert await claim(w.env, root.id, **SLOW) is None


async def test_a_solo_goal_root_keeps_the_debounce(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    root, _row = await started(w, await active(w))
    await record(w.env, root)
    assert await due_of(w.env, root.id) > datetime.now(UTC) + timedelta(seconds=50)
    assert await claim(w.env, root.id, **SLOW) is None


async def test_a_chat_root_keeps_the_debounce(env_factory):  # noqa: F811
    from f099_support import CONT

    env = await env_factory(**CONT)
    root = await make_root(env)
    await record(env, root)
    assert await due_of(env, root.id) > datetime.now(UTC) + timedelta(seconds=50)
    assert await claim(env, root.id, **SLOW) is None


# ---- the first result is not evidence ----------------------------------------------------------------------------


async def synthetic_first(w, root) -> uuid.UUID:
    """The session's first task, run as the worker runs it (no model), and its result recorded for the root."""
    task = await w.env.heart.subtasks.get(uuid.UUID(root.source_id))
    _text, result = await execute_hardened(
        task, "subtask-first", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings
    )
    assert result.ok and w.model.calls == []
    await record(w.env, root, body=result.report.summary)
    return task.id


async def test_the_synthetic_first_result_is_not_listed_or_accepted_but_a_members_is(runner_env):  # noqa: F811
    w = await team_world(runner_env)
    _goal, root, row = await team_session(w)
    first = await synthetic_first(w, root)
    member = await make_child(w.env, root)
    member_id = uuid.UUID(member.source_id)
    await w.env.heart.subtasks.complete(member_id, "Merged the notes. " * 4, final_outcome="completed")
    scope = evidence.Scope(w.env.agent, root.id, row.started_at, w.env.settings.workspace_dir, team=True)
    async with w.env.db.session() as s:
        listed = {c.ref for c in await evidence.citeable(s, scope, limit=50)}
        assert f"subtask:{first}" not in listed and f"subtask:{member_id}" in listed
        for given in (str(first), str(first)[:8]):
            assert (await evidence.check(s, scope, f"subtask:{given}")).refusal is not None
        assert (await evidence.check(s, scope, f"subtask:{str(member_id)[:8]}")).ref == f"subtask:{member_id}"
    plan = (await w.chain.turn_context(root.id)).tools["goal_plan"][1]
    assert (await plan(steps=[{"text": "Merge the notes"}]))[1] is False
    said, refused = await plan(steps=[{"id": "s1", "status": "closed", "evidence": [f"subtask:{first}"]}])
    assert refused and "is not a completed subtask of this work" in said
    said, refused = await plan(steps=[{"id": "s1", "status": "closed", "evidence": [f"subtask:{member_id}"]}])
    assert refused is False, said
