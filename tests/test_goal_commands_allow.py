"""The owner allows a goal that exists to run any command (``GoalStore.allow_commands``): a draft is armed as at its
creation, an active or paused goal gets its end at once, each refusal in its own words with nothing written, the limit
on goals in the mode counted after the agent's lock (two requests at once leave one), and every end of the mode ends a
goal allowed later as it ends one created so."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from f099_support import env_factory, runner_env, set_intention  # noqa: F401
from goal_routes_support import until_blocked_by
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import func, select, text, update
from test_goal_commands_lineage import REFUSED, _lineage_world
from test_goal_commands_store import ON, _ask, _db_now, _draft, _mode_rows, _rows, _session, _store
from test_goals_driver import _active, _started, _world

from nous.api import tool_policy
from nous.config import Settings
from nous.goals import commands as C
from nous.goals.commands import CommandsRequest, confirm_sentence, not_usable
from nous.goals.driver import GoalDriver
from nous.goals.modes import ModeSweeper
from nous.goals.store import GoalRefused, GoalStore
from nous.storage.models import Goal

pytestmark = pytest.mark.postgres_only

PAUSES = ("owner", "budget", "stalled", "waiting_for_owner", "error", "deadline")


async def _allow(store: GoalStore, goal: Goal, request: CommandsRequest | None = None, **over) -> Goal:
    return await store.allow_commands(goal.id, request or _ask(), **{"actor": "owner", "proof": "proxy", **over})


async def _approved(store: GoalStore, **over) -> Goal:
    return await store.approve((await _draft(store, **over)).id, actor="owner")


async def _set(store: GoalStore, goal: Goal, **values) -> Goal:
    async with store._db.session() as s:
        await s.execute(update(Goal).where(Goal.id == goal.id).values(**values))
        await s.commit()
    return await store.get(goal.id)


async def _paused(store: GoalStore, reason: str) -> Goal:
    return await _set(store, await _approved(store), state="paused", pause_reason=reason, next_wake_at=None)


def _mode(goal: Goal) -> tuple:
    return goal.mode, goal.mode_hours, goal.mode_until


CONTAINED = ("contained", None, None)


async def _refused(store: GoalStore, goal: Goal, sentence: str, request: CommandsRequest | None = None, **over) -> None:
    """Refused in these words, with no row written and the goal as it was."""
    before, rows = await store.get(goal.id), len(await _rows(store, goal.id))
    with pytest.raises(GoalRefused) as exc:
        await _allow(store, goal, request, **over)
    assert str(exc.value) == sentence
    after = await store.get(goal.id)
    assert (_mode(after), after.state, after.updated_at) == (_mode(before), before.state, before.updated_at)
    assert len(await _rows(store, goal.id)) == rows


# ---- what it writes ---------------------------------------------------------------------------------------------


async def test_a_draft_is_armed_as_at_its_creation_and_its_time_starts_at_approval(db):
    store = _store(db)
    goal = await _allow(store, await _draft(store))
    assert (goal.state, *_mode(goal)) == ("draft", "commands", 5, None)
    [_created, armed] = await _rows(store, goal.id)
    assert (armed.kind, armed.actor, armed.text) == ("state", "owner", C.armed_text(5))
    created = (await _mode_rows(store, (await _draft(store, commands=_ask())).id))[-1]
    assert (armed.text, armed.actor, armed.evidence) == (created.text, created.actor, created.evidence)
    assert armed.evidence == ["mode:armed", "via:proxy"]
    goal = await store.approve(goal.id, actor="owner")
    assert goal.mode_until == goal.approved_at + timedelta(hours=5)


async def test_an_active_goal_gets_its_end_at_once(db):
    store = _store(db)
    goal = await _approved(store)
    before, rows = await _db_now(store), len(await _rows(store, goal.id))
    allowed = await _allow(store, goal, proof="owner")
    after = await _db_now(store)
    assert (allowed.mode, allowed.mode_hours) == ("commands", 5)
    assert before <= allowed.mode_until - timedelta(hours=5) <= after
    written = (await _rows(store, goal.id))[rows:]
    assert [(r.kind, r.actor, r.text, r.evidence) for r in written] == [
        ("state", "owner", C.on_text(allowed.mode_until), ["mode:on", "via:owner"])
    ]
    for column in ("state", "pause_reason", "next_wake_at", "pending_request", "deadline_at", "approved_at"):
        assert getattr(allowed, column) == getattr(goal, column), column


@pytest.mark.parametrize("reason", PAUSES)
async def test_a_paused_goal_gets_its_end_at_once_and_uses_it_once_resumed(db, reason):
    store = _store(db)
    goal = await _allow(store, await _paused(store, reason))
    assert (goal.state, goal.pause_reason, goal.mode) == ("paused", reason, "commands")
    now = await _db_now(store)
    assert now < goal.mode_until <= now + timedelta(hours=5)
    assert not_usable(goal, now=now, settings=store._settings) == C.NOT_USABLE["paused"]
    assert (await _mode_rows(store, goal.id))[-1].evidence == ["mode:on", "via:proxy"]
    resumed = await store.resume(goal.id, actor="owner")
    assert (resumed.state, *_mode(resumed)) == ("active", *_mode(goal))


@pytest.mark.parametrize("proposer", ["owner", "host"])
async def test_a_goal_the_owner_or_the_host_command_made_can_be_allowed(db, proposer):
    store = _store(db)
    assert (await _allow(store, await _approved(store, proposed_by=proposer))).mode == "commands"


async def test_the_spaces_around_the_sentence_are_aside(db):
    store = _store(db)
    assert (await _allow(store, await _approved(store), _ask(5, f"  {confirm_sentence(5)} "))).mode == "commands"


# ---- the refusals -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("actor", ["host", "chain", "harness"])
async def test_only_the_owner_allows_a_goal(db, actor):
    store = _store(db)
    await _refused(store, await _approved(store), C.PROPOSER, actor=actor)


async def test_with_the_flag_off_no_goal_is_allowed_whatever_was_typed(db):
    store = _store(db, goal_commands_enabled=False)
    goal = await _approved(store)
    await _refused(store, goal, C.NOT_ALLOWED)
    await _refused(store, goal, C.NOT_ALLOWED, _ask(0, "no"))


async def test_allowing_needs_the_routes_proof(db):
    store = _store(db)
    goal = await _approved(store)
    with pytest.raises(ValueError):
        await _allow(store, goal, proof=None)
    assert _mode(await store.get(goal.id)) == CONTAINED


@pytest.mark.parametrize("approve", [False, True])
async def test_a_goal_the_agent_proposed_is_refused(db, approve):
    store = _store(db)
    goal = await (_approved if approve else _draft)(store, proposed_by="agent")
    await _refused(store, goal, C.AGENT_GOAL)


@pytest.mark.parametrize("state", ["done", "failed", "cancelled"])
async def test_a_finished_goal_is_refused(db, state):
    store = _store(db)
    goal = await _approved(store)
    goal = await _set(store, goal, state=state, finished_at=goal.approved_at, next_wake_at=None)
    await _refused(store, goal, C.NOT_LIVE)


async def test_a_goal_in_the_mode_is_refused_until_it_is_returned(db):
    store = _store(db)
    await _refused(store, await _draft(store, commands=_ask()), C.ALREADY_ON)
    goal = await _allow(store, await _approved(store))
    await _refused(store, goal, C.ALREADY_ON)
    # Its end has passed and the sweep has not been: still in the mode.
    goal = await _set(store, goal, mode_until=goal.approved_at - timedelta(seconds=1))
    await _refused(store, goal, C.ALREADY_ON)
    await ModeSweeper(db, store._settings, store).expire()
    assert (await _allow(store, goal)).mode == "commands"


@pytest.mark.parametrize("hours", [0, -1, 25, 2161, True, "5", 5.0])
@pytest.mark.parametrize("approve", [False, True])
async def test_the_hours_are_a_whole_number_within_the_ceiling(db, hours, approve):
    store = _store(db)
    goal = await (_approved if approve else _draft)(store)
    request = CommandsRequest(hours, confirm_sentence(int(hours)))
    await _refused(store, goal, "Hours must be a whole number from 1 to 24.", request)


async def test_a_drafts_hours_are_within_its_length(db):
    store = _store(db, goal_commands_max_hours=2160)
    goal = await _draft(store, overrides={"deadline_days": 3})
    await _refused(store, goal, "Hours must be a whole number from 1 to 72.", _ask(73))
    assert (await _allow(store, goal, _ask(72))).mode_hours == 72


@pytest.mark.parametrize("paused", [False, True])
async def test_an_approved_goals_hours_are_the_whole_hours_to_its_deadline(db, paused):
    store = _store(db, goal_commands_max_hours=2160)
    goal = await _approved(store)
    if paused:
        goal = await store.pause(goal.id, actor="owner")
    goal = await _set(store, goal, deadline_at=func.clock_timestamp() + timedelta(hours=5, minutes=30))
    await _refused(store, goal, "Hours must be a whole number from 1 to 5.", _ask(6))
    allowed = await _allow(store, goal, _ask(5))
    assert allowed.mode_until <= allowed.deadline_at


@pytest.mark.parametrize("left", [timedelta(minutes=59), timedelta(minutes=-5)])
async def test_with_less_than_an_hour_to_its_deadline_a_goal_is_refused(db, left):
    store = _store(db)
    goal = await _approved(store)
    goal = await _set(store, goal, deadline_at=func.clock_timestamp() + left)
    await _refused(store, goal, C.NO_TIME, _ask(1))


@pytest.mark.parametrize(
    "typed",
    [
        "Allow this goal to run any command for 5 hours",
        "allow this goal to run any command for 6 hours",
        "allow this goal to run any command",
        "",
    ],
)
async def test_the_sentence_is_typed_as_shown(db, typed):
    store = _store(db)
    for goal in (await _draft(store), await _approved(store)):
        await _refused(store, goal, C.CONFIRM, _ask(5, typed))


async def test_a_failed_journal_row_leaves_the_goal_contained(db, monkeypatch):
    store = _store(db)
    goal = await _approved(store)

    def failing(self, *args, **kw):
        raise RuntimeError("the journal insert failed")

    monkeypatch.setattr(GoalStore, "add_journal_row", failing)
    with pytest.raises(RuntimeError):
        await _allow(store, goal)
    assert _mode(await store.get(goal.id)) == CONTAINED


@pytest.mark.parametrize(
    "values",
    [
        {"mode": "commands", "mode_hours": 1, "mode_until": func.clock_timestamp() + timedelta(hours=1)},
        {"state": "cancelled", "finished_at": func.clock_timestamp(), "next_wake_at": None},
    ],
)
async def test_the_update_holds_only_for_the_goal_as_it_was_read(db, monkeypatch, values):
    """Anything that changed the goal between the read and the UPDATE (here in the same transaction) refuses it."""
    store = _store(db)
    goal = await _approved(store)

    async def changing(self, s, goal_row, now):
        statement = update(Goal).where(Goal.id == goal_row.id).values(**values)
        await s.execute(statement.execution_options(synchronize_session=False))

    monkeypatch.setattr(GoalStore, "_one_at_a_time", changing)
    rows = len(await _rows(store, goal.id))
    with pytest.raises(GoalRefused, match="changed meanwhile; nothing was done"):
        await _allow(store, goal)
    after = await store.get(goal.id)
    assert (after.state, *_mode(after)) == ("active", *CONTAINED) and len(await _rows(store, goal.id)) == rows


# ---- the limit --------------------------------------------------------------------------------------------------


async def test_another_goal_in_the_mode_holds_the_place(db):
    store = _store(db)
    first = await _allow(store, await _approved(store))
    active, paused = await _approved(store), await _paused(store, "owner")
    for goal in (active, paused):
        await _refused(store, goal, C.ONE_AT_A_TIME)
    armed = await _allow(store, await _draft(store))  # a draft's choice is counted when it is approved
    with pytest.raises(GoalRefused, match=C.ONE_AT_A_TIME):
        await store.approve(armed.id, actor="owner")
    await store.pause(first.id, actor="owner")  # a paused goal still holds the place
    await _refused(store, active, C.ONE_AT_A_TIME)
    await store.return_to_contained(first.id, actor="owner")
    assert (await _allow(store, active)).mode == "commands"


async def test_another_agents_goal_does_not_hold_the_place(db):
    await _allow(one := _store(db), await _approved(one))
    other = _store(db)
    assert (await _allow(other, await _approved(other))).mode == "commands"


async def test_the_limit_is_the_hosts(db):
    store = _store(db, goal_commands_max_goals=2)
    first, second, third = [await _approved(store) for _ in range(3)]
    await _allow(store, first)
    await _allow(store, second)
    words = "Other goals may run any command already. At most 2 can at a time."
    await _refused(store, third, words)
    object.__setattr__(store._settings, "goal_commands_max_goals", 1)  # lowered: none of the two is ended
    assert [(await store.get(g.id)).mode for g in (first, second)] == ["commands", "commands"]
    await _refused(store, third, C.ONE_AT_A_TIME)


def test_the_limit_is_one_by_default_and_bounded():
    assert Settings(_env_file=None).goal_commands_max_goals == 1 == C.max_goals(object())
    for wrong in (0, 21):
        with pytest.raises(ValueError):
            Settings(_env_file=None, goal_commands_max_goals=wrong)


# ---- two requests at once ---------------------------------------------------------------------------------------


def _hold_after_the_count(monkeypatch, goal: Goal) -> tuple[asyncio.Event, asyncio.Event]:
    """``goal``'s request stops after it took the agent's lock and counted, before its UPDATE: (held, release)."""
    real = GoalStore._one_at_a_time
    holding, release = asyncio.Event(), asyncio.Event()

    async def held(self, s, goal_row, now):
        await real(self, s, goal_row, now)
        if goal_row.id == goal.id and not holding.is_set():
            holding.set()
            await release.wait()

    monkeypatch.setattr(GoalStore, "_one_at_a_time", held)
    return holding, release


async def _until_waiting(store: GoalStore, event: str) -> None:
    """Until one backend waits on a lock of this kind (``advisory``, or a row: ``transactionid`` or ``tuple``)."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND (wait_event = 'advisory') = :advisory AND datname = current_database()"
    )
    for _ in range(250):
        async with store._db.session() as s:
            if await s.scalar(query, {"advisory": event == "advisory"}):
                return
        await asyncio.sleep(0.02)
    raise AssertionError(f"no request waited on a lock: {event}")


@pytest.mark.parametrize("first_approves", [False, True])
@pytest.mark.parametrize("second_approves", [False, True])
async def test_two_goals_at_once_leave_one_in_the_mode(db, monkeypatch, first_approves, second_approves):
    """The first request holds the agent's lock before its commit; the second waits for it, then counts the first."""
    store = _store(db)

    async def ready(approves: bool) -> Goal:
        return await (_draft(store, commands=_ask()) if approves else _approved(store))

    async def send(goal: Goal, approves: bool) -> Goal:
        return await (store.approve(goal.id, actor="owner") if approves else _allow(store, goal))

    one, two = await ready(first_approves), await ready(second_approves)
    holding, release = _hold_after_the_count(monkeypatch, one)
    first = asyncio.create_task(send(one, first_approves))
    await asyncio.wait_for(holding.wait(), 10)
    second = asyncio.create_task(send(two, second_approves))
    await _until_waiting(store, "advisory")
    release.set()
    assert (await first).mode_until is not None
    with pytest.raises(GoalRefused) as exc:
        await second
    assert str(exc.value) == C.ONE_AT_A_TIME
    assert (await store.get(two.id)).mode_until is None


async def test_two_requests_for_one_goal_leave_one_row(db, monkeypatch):
    store = _store(db)
    goal = await _approved(store)
    holding, release = _hold_after_the_count(monkeypatch, goal)
    first = asyncio.create_task(_allow(store, goal, _ask(5)))
    await asyncio.wait_for(holding.wait(), 10)
    second = asyncio.create_task(_allow(store, goal, _ask(6)))
    await _until_waiting(store, "row")
    release.set()
    assert (await first).mode_hours == 5
    with pytest.raises(GoalRefused) as exc:
        await second
    assert str(exc.value) == C.ALREADY_ON
    assert (await store.get(goal.id)).mode_hours == 5 and len(await _mode_rows(store, goal.id)) == 1


async def test_the_goals_row_is_locked_before_the_agents_lock(db):
    """The order of every caller (the goal's row, then the agent's lock): a request waiting for the row holds no lock of
    the agent's, so no two requests wait for each other."""
    store = _store(db)
    goal = await _approved(store)
    key = func.hashtextextended(f"nous-goal-commands:{store.agent_id}", 0)
    async with db.session() as holder:
        await holder.execute(select(Goal.id).where(Goal.id == goal.id).with_for_update())
        pid = await holder.scalar(select(func.pg_backend_pid()))
        waiting = asyncio.create_task(_allow(store, goal))
        await asyncio.wait_for(until_blocked_by(db, pid), 10)
        async with db.session() as s:
            assert await s.scalar(select(func.pg_try_advisory_xact_lock(key))) is True
        await holder.rollback()
    assert (await waiting).mode == "commands"


async def test_a_request_refused_for_what_it_says_never_waits_for_the_agents_lock(db, monkeypatch):
    store = _store(db)
    one, two = await _approved(store), await _approved(store)
    holding, release = _hold_after_the_count(monkeypatch, one)
    first = asyncio.create_task(_allow(store, one))
    await asyncio.wait_for(holding.wait(), 10)
    with pytest.raises(GoalRefused) as exc:
        await asyncio.wait_for(_allow(store, two, _ask(5, "yes")), 10)
    assert str(exc.value) == C.CONFIRM
    release.set()
    await first


async def test_a_pause_during_the_request_waits_for_it_and_keeps_the_mode(db, monkeypatch):
    store = _store(db)
    goal = await _approved(store)
    holding, release = _hold_after_the_count(monkeypatch, goal)
    allowing = asyncio.create_task(_allow(store, goal))
    await asyncio.wait_for(holding.wait(), 10)
    pausing = asyncio.create_task(store.pause(goal.id, actor="owner"))
    await _until_waiting(store, "row")
    release.set()
    assert (await allowing).state == "active"
    paused = await pausing
    assert (paused.state, paused.mode) == ("paused", "commands") and paused.mode_until is not None


# ---- the ends of a goal allowed later ---------------------------------------------------------------------------


@pytest.mark.parametrize("end", ["returned", "expired", "stopped", "paused"])
async def test_each_end_ends_it_and_it_can_be_allowed_again_with_a_new_sentence(db, end):
    store = _store(db)
    goal = await _approved(store)
    await _session(store, goal)
    goal = await _allow(store, goal)
    if end == "returned":
        await store.return_to_contained(goal.id, actor="owner", proof="owner")
    elif end == "expired":
        await _set(store, goal, mode_until=goal.approved_at - timedelta(seconds=1))
        assert await ModeSweeper(db, store._settings, store).expire() == 1
    elif end == "stopped":
        await store.stop(goal.id, actor="owner")
    else:
        driver = GoalDriver(db, store._settings, None, store, None)
        async with db.session() as s:
            assert await driver._lock_active(s, goal.id) is not None
            assert await driver._paused(s, goal.id, "stalled", "Paused: stalled.", evidence=["stop:stalled"])
            await s.commit()
    ended = await store.get(goal.id)
    assert _mode(ended) == CONTAINED
    assert [r.evidence[:2] for r in await _mode_rows(store, goal.id)][1:] == [["mode:off", f"why:{end}"]]
    await _refused(store, ended, C.CONFIRM, CommandsRequest(3, confirm_sentence(5)))
    again = await _allow(store, ended, _ask(3))  # a stop still asked of its session does not refuse it
    assert (again.mode, again.mode_hours, again.pending_request) == ("commands", 3, ended.pending_request)


async def test_a_cancel_of_its_chain_before_it_was_allowed_still_pauses_and_returns_it(env_factory):  # noqa: F811
    """The owner cancels the session's chain, then allows the goal before the driver has closed the session: the close
    pauses the goal and returns it to contained, with the rows that say so."""
    w = await _world(env_factory, **ON)
    assert w.env.settings.goal_commands_enabled
    goal = await _active(w, proposed_by="owner")
    root, _session_row = await _started(w, goal)
    await set_intention(
        w.env, root.id, state="cancelled", close_reason="cancelled", root_cancelled_at=datetime.now(UTC)
    )
    allowed = await _allow(w.store, goal)
    assert (allowed.state, allowed.mode, allowed.pending_request) == ("active", "commands", None)
    assert (await w.driver.tick()).closed == 1
    closed = await w.store.get(goal.id)
    assert (closed.state, closed.pause_reason, *_mode(closed)) == ("paused", "owner", *CONTAINED)
    rows = await _rows(w.store, goal.id)
    assert "Paused: the owner cancelled session 1's chain." in [r.text for r in rows]
    assert [(r.actor, r.evidence, r.text) for r in await _mode_rows(w.store, goal.id)] == [
        ("owner", ["mode:on", "via:proxy"], C.on_text(allowed.mode_until)),
        ("harness", ["mode:off", "why:stopped"], C.ENDED["stopped"]),
    ]


# ---- a session that is running ----------------------------------------------------------------------------------


async def test_a_session_that_is_running_runs_any_command_from_its_next_call(env_factory):  # noqa: F811
    w, goal, view, runner, _root, _session_row, first = await _lineage_world(env_factory, in_mode=False)
    for name, value in ON.items():
        object.__setattr__(w.env.settings, name, value)

    def refusal():
        return runner._authorize_tool_call(first, "bash", frozenset({"bash"}), "s", REFUSED)

    assert refusal() is not None
    await _allow(w.store, goal)
    assert refusal() is not None  # the runner's view has not been read again
    assert await view.refresh_goal(goal.id)
    assert refusal() is None
    tools = runner._offered_tools(first, "task", is_subtask=True, tool_filter=None, refuse_active=False)
    [bash] = [t for t in tools if t["name"] == "bash"]
    assert tool_policy.COMMANDS_BASH_LEAD in bash["description"]
    await w.store.pause(goal.id, actor="owner")
    assert await view.refresh_goal(goal.id) and refusal() is not None
