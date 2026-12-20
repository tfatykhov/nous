"""A task the check stopped twice is dropped when its member is given other work: the owner's request is withdrawn in
every state it can be in, and a later yes or a re-ask is refused. And a refusal for a secret says what matched."""

from __future__ import annotations

import asyncio
import re

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from sqlalchemy import select
from test_goal_teams_ask import ASK, TWICE, asked, proposals, turn, yes
from test_goal_teams_assign import CLEAN, FOUND, OUT, Client, assign, finish, rows, runs, tools, world

from nous.brain import continuation
from nous.goals.team_tools import secret_found
from nous.storage.models import Intention, ResultInbox, TeamMessage

pytestmark = pytest.mark.postgres_only

NEW = {**OUT, "brief": "Find what Tool A costs a month.", "title": "Find the price again"}
DROPPED_SAID = (
    "Task 1 (held for the owner) was dropped: its member Researcher 1 was given task 2; "
    "the owner's request is withdrawn."
)


async def log(w) -> list[str]:
    async with w.db.session() as s:
        found = await s.execute(
            select(TeamMessage.body).where(TeamMessage.agent_id == w.agent, TeamMessage.kind == "note")
        )
        return list(found.scalars())


async def test_a_new_task_before_the_request_is_written_withdraws_it(runner_env, tmp_path):  # noqa: F811
    # Session 3's order: the held task's request is staged in the turn, and the member is given another task before it
    # is written.
    third = [use("task_assign", **NEW)]
    w = await world(runner_env, tmp_path, *TWICE, third, [ASK])
    await turn(w, Client(FOUND, FOUND, CLEAN))
    first, second = await rows(w)
    assert (first.not_started, first.run_id) == ("dropped", None) and second.run_id is not None
    assert [p.state for p in await proposals(w)] == ["cancelled"]  # never written for the owner
    assert DROPPED_SAID in str(w.model.calls)
    assert any("Task 1" in line and "dropped" in line for line in await log(w))


async def test_a_new_task_after_the_request_was_pushed_cancels_it(runner_env, tmp_path):  # noqa: F811
    # Session 4's order: the request is pending with the owner when the member is given another task.
    w, proposal = await asked(runner_env, tmp_path)
    text, is_error = await assign(w, NEW, on=tools(w, arrival_n=2, client=Client(CLEAN)))
    assert not is_error and DROPPED_SAID in text
    assert [p.state for p in await proposals(w)] == ["cancelled"]
    assert [t.not_started for t in await rows(w)] == ["dropped", None]
    # the owner's yes comes late
    done = await yes(w, proposal)
    assert (done.state, done.refusal) == ("cancelled", "ended")
    assert len(await rows(w)) == 2 and sum(t.run_id is not None for t in await rows(w)) == 1
    text, started = await tools(w, arrival_n=3).start_asked(proposal.arguments)
    assert not started and "was dropped" in text and "the request is withdrawn" in text


async def test_a_re_ask_of_a_dropped_task_is_refused(runner_env, tmp_path):  # noqa: F811
    w, _proposal = await asked(runner_env, tmp_path)
    await assign(w, NEW, on=tools(w, arrival_n=2, client=Client(CLEAN)))
    await finish(w, (await runs(w))[0])  # the new task is done: its member is free again
    text, is_error = await assign(w, OUT, on=tools(w, arrival_n=3, client=Client(FOUND)), task=1, justify="Please.")
    assert is_error and "task 1 was dropped" in text and "Give its work out as a new task" in text
    assert [t.not_started for t in await rows(w)] == ["dropped", None]


async def test_a_task_for_another_member_leaves_the_held_task_alone(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    text, is_error = await assign(w, NEW, on=tools(w, arrival_n=2, client=Client(CLEAN)), member="Researcher 2")
    assert not is_error and "dropped" not in text
    assert [t.not_started for t in await rows(w)] == ["found_twice", None]
    assert [p.state for p in await proposals(w)] == ["pending"]
    assert (await yes(w, proposal)).state != "cancelled"


async def test_the_hold_says_up_front_that_other_work_drops_it(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    on = tools(w, client=Client(FOUND))
    await assign(w, OUT, on=on)
    text, _ = await assign(w, OUT, on=on, task=1, justify="It needs it.")
    assert "Giving its member another task drops it and withdraws the request." in text


# ---- the secret refusal says what matched ----------------------------------------------------------------------


def runs_of_four(value: str) -> set[str]:
    return {value[i : i + 4] for i in range(len(value) - 3)}


def leaks(value: str, text: str) -> bool:
    return any(run in text for run in runs_of_four(value))


CASES = [
    ("key " + "AKIA" + "QZ7XK2M9PV4RT8WN", 'after "key" a 20-character value (a cloud access-key pattern)', ""),
    ("token: " + "ghp_" + "Zq7Xk2M9pV4rT8wN" + "b3Yc5Hd6Je1Lf0Ga2", 'after "token" a 37-character', ""),
    ("DB_PASSWORD=" + "hunter2Qz", 'after "password" a 9-character value (an environment-variable pattern)', ""),
    ("password: " + "Tr0ub4dor3xq", 'after "password" a 12-character value', ""),
]


@pytest.mark.parametrize(("text", "words", "_label"), CASES)
def test_a_secret_is_described_by_kind_length_and_label_never_by_value(text, words, _label):
    said = secret_found(text)
    assert said is not None and words in said
    value = re.split(r"[:= ]\s*", text)[-1]
    assert not leaks(value, said)


def test_a_label_that_is_itself_a_secret_is_left_out():
    value = "ghp_" + "Zq7Xk2M9pV4rT8wN" + "b3Yc5Hd6Je1Lf0Ga2"
    said = secret_found(f"{'sk-' + 'a' * 24} {value}")
    assert said is not None and "sk-" not in said and "aaaa" not in said


@pytest.mark.parametrize("field", ["brief", "title"])
async def test_the_brief_refusal_says_what_matched(runner_env, tmp_path, field, caplog):  # noqa: F811
    w = await world(runner_env, tmp_path)
    value = "AKIA" + "QZ7XK2M9PV4RT8WN"
    text, is_error = await assign(w, OUT, **{field: f"use the key {value}"})
    assert is_error and f"{field} holds what looks like a password or a key; a task is never given one." in text
    assert 'after "key" a 20-character value (a cloud access-key pattern)' in text
    assert not leaks(value, text) and not leaks(value, caplog.text)


async def test_the_input_refusal_says_what_matched(runner_env, tmp_path, caplog):  # noqa: F811
    w = await world(runner_env, tmp_path)
    value = "sk-" + "Zq7Xk2M9pV4rT8wNb3Yc5Hd6"
    w.env.settings._team_shareable_folders = ("notes",)  # an online task is given files of a listed folder only
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "a.md").write_text(f"use {value}")
    text, is_error = await assign(w, OUT, inputs=["notes/a.md"])
    assert is_error and "input 1 holds" in text and "a 27-character value (an API-key pattern)" in text
    assert not leaks(value, text) and not leaks(value, caplog.text)


# ---- a yes racing with the drop has one winner ---------------------------------------------------------------------


async def test_a_yes_that_came_first_wins_the_row_and_the_start_refuses_the_dropped_task(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    async with w.db.session() as s:  # the yes is recorded; nothing has started the task yet
        done = await continuation.decide_proposal(
            s, w.agent, proposal.id, approve=True, actor="owner", settings=w.env.settings
        )
        await s.commit()
    assert done.state == "approved"
    text, is_error = await assign(w, NEW, on=tools(w, arrival_n=2, client=Client(CLEAN)))
    assert not is_error and DROPPED_SAID in text
    assert [p.state for p in await proposals(w)] == ["approved"]  # the update found nothing pending
    text, started = await tools(w, arrival_n=3).start_asked(proposal.arguments)
    assert not started and "was dropped" in text


async def test_a_yes_that_comes_while_the_drop_is_uncommitted_waits_and_is_refused(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    [held] = await rows(w)
    on = tools(w, arrival_n=2)
    async with w.db.session() as s:  # the assignment's transaction: the proposal row is updated, not committed
        await on._withdraw(s, held)
        late = asyncio.create_task(yes(w, proposal))
        await asyncio.sleep(1)
        assert not late.done()  # it waits on the row: it takes the root, then the proposal, and never the session
        await s.commit()
    done = await asyncio.wait_for(late, 30)
    assert (done.state, done.refusal) == ("cancelled", "ended")
    await on._after_drop()  # settles what the intention was told, after the commit


# ---- the label is a word from a fixed list, in its canonical spelling, never the text's own -------------------------


def test_a_neighbour_that_is_a_password_is_not_the_label():
    neighbour = "s3cr" + "etVal9"
    said = secret_found(f"pass: {neighbour} " + "AKIA" + "QZ7XK2M9PV4RT8WN")
    assert said == "a 20-character value (a cloud access-key pattern)"


def test_the_head_of_a_key_split_by_a_hyphen_is_not_the_label():
    head = "Zk3pQ9"
    said = secret_found(f"{head}-" + "ab12" * 8)
    assert said is not None and head not in said and "after" not in said


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("X-API-KEY: " + "Zq7Xk2M9pV4rT8wN", "api_key"),
        ("Authorization: Bearer " + "Zq7Xk2M9pV4rT8wN", "authorization"),
        ("MY_CLIENT_SECRET=" + "Zq7Xk2M9pV4rT8wN", "client_secret"),
        ("the TOKEN " + "AKIA" + "QZ7XK2M9PV4RT8WN", "token"),
    ],
)
def test_the_label_is_written_in_its_listed_spelling(text, label):
    said = secret_found(text)
    assert said is not None and said.startswith(f'after "{label}" ')


# ---- a settle that was lost is backstopped by the sweep that wakes terminal arrivals --------------------------------


async def test_an_arrival_whose_withdrawn_request_was_never_settled_is_woken_by_the_sweep(runner_env, tmp_path):  # noqa: F811
    w, _proposal = await asked(runner_env, tmp_path)
    on = tools(w, arrival_n=2, client=Client(CLEAN))

    async def lost():  # the process died after the assignment's commit
        on._withdrawing.clear()

    on._after_drop = lost

    async def waiting() -> int:
        async with w.db.session() as s:
            found = await s.execute(
                select(Intention.id).where(Intention.agent_id == w.agent, Intention.state == "awaiting_owner")
            )
            return len(list(found.scalars()))

    assert await waiting() == 1
    assert not (await assign(w, NEW, on=on))[1]
    assert [p.state for p in await proposals(w)] == ["cancelled"] and await waiting() == 1
    async with w.db.session() as s:
        woken = await continuation.wake_terminal_arrivals(s, w.agent, settings=w.env.settings)
        await s.commit()
    assert len(woken) == 1 and await waiting() == 0


async def test_a_dropped_task_counts_as_not_started_because_of_a_check(runner_env, tmp_path):  # noqa: F811
    from nous.autonomy.team import check_counts

    w, _proposal = await asked(runner_env, tmp_path)
    async with w.db.session() as s:
        assert (await check_counts(s, w.agent))["not_started"] == 1
    assert not (await assign(w, NEW, on=tools(w, arrival_n=2, client=Client(CLEAN))))[1]
    async with w.db.session() as s:  # task 1 is dropped now, and still counted
        assert (await check_counts(s, w.agent))["not_started"] == 1


async def test_the_drop_takes_the_root_before_the_proposal_so_an_owner_action_cannot_deadlock_with_it(
    runner_env,  # noqa: F811
    tmp_path,
):
    w, proposal = await asked(runner_env, tmp_path)
    # The owner's side, in its order: the root, then (after a pause) the proposal. With the assignment taking the
    # proposal's row first and the root after (the subtask's start), the two wait on each other and Postgres aborts one.
    async with w.db.session() as owner:
        await continuation._lock_root(owner, w.agent, w.root.id)
        late = asyncio.create_task(assign(w, NEW, on=tools(w, arrival_n=2, client=Client(CLEAN))))
        await asyncio.sleep(2)  # past the deadlock timeout (1 s): the assignment is waiting on the root, not the row
        assert not late.done()
        await continuation._load_proposal(owner, w.agent, proposal.id, lock=True)
        await owner.commit()
    text, is_error = await asyncio.wait_for(late, 60)
    assert not is_error and DROPPED_SAID in text
    assert [p.state for p in await proposals(w)] == ["cancelled"]


async def test_lead_drop_withdraws_request_and_tells_waiting_intention(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    async with w.db.session() as s:
        waiting = (
            await s.scalars(
                select(Intention.id).where(Intention.agent_id == w.agent, Intention.state == "awaiting_owner")
            )
        ).one()
    turn = tools(w, arrival_n=2)
    withdraw = turn._withdraw

    async def check_lock(s, task):
        # A concurrent decision cannot take the root before the proposal is withdrawn.
        async with w.db.session() as other:
            root = select(Intention.id).where(Intention.id == proposal.root_id)
            assert await other.scalar(root.with_for_update(skip_locked=True)) is None
        await withdraw(s, task)

    turn._withdraw = check_lock
    said, error = await turn.task_drop(task=1, why="We no longer need this.")
    assert not error, said
    [task] = await rows(w)
    assert task.not_started == "dropped" and task.dropped_at and task.dropped_why == "We no longer need this."
    assert [p.state for p in await proposals(w)] == ["cancelled"]
    async with w.db.session() as s:
        receipt = (
            await s.scalars(
                select(ResultInbox).where(ResultInbox.source_id == continuation._receipt_id(proposal.id, waiting))
            )
        ).one()
        assert receipt.msg_type == "INFORM"
    assert (await yes(w, proposal)).state == "cancelled"
    said, started = await turn.start_asked(proposal.arguments)
    assert not started and "you dropped it" in said and "member" not in said, said
    said, error = await assign(w, OUT, task=1, on=turn)
    assert error and "you dropped it" in said and "member" not in said, said
    assert not await runs(w)


async def test_lead_can_clear_a_stopped_task_after_its_input_fails(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    first = tools(w, client=Client(CLEAN, FOUND))
    assert not (await assign(w, OUT, on=first, member="Ann"))[1]
    await assign(w, OUT, on=first, after=[1])
    assert (await rows(w))[1].not_started == "found"
    await finish(w, (await runs(w))[0], status="failed", final_outcome="errored")
    turn = tools(w, arrival_n=2)
    for verb in ("task", "continues"):
        said, error = await assign(w, OUT, on=turn, **{verb: 2})
        assert error and "first redo task 1 with continues=1, then this one with continues=2" in said, said
    assert "first redo task 1 with continues=1" in await turn._team_status()
    said, error = await turn.task_drop(task=2, why="No source.")
    assert not error, said
    said, error = await assign(w, OUT, task=2, on=turn)
    assert error and "you dropped it" in said, said
    assert (await rows(w))[1].not_started == "dropped"
    status = await turn._team_status()
    assert "you dropped it" in status and "member was given other work" not in status
