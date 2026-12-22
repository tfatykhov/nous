"""The 145 redo cases for PR 1099. Assignment, replay and drops use real session rows."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from team_support import team_task
from test_goal_teams_assign import PRIVATE, assign, tools, world

from nous.goals import review_flow, team_tools, team_view
from nous.goals.team_work import TaskView
from nous.storage.models import Subtask, TeamTask

HAIKU, SONNET, OPUS = ALL = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5")


def view(n, state="done", parent=None, *, after=(), dropped=None, model=SONNET, online=False, revised=False):
    reason = {"stopped_once": "found", "stopped_twice": "found_twice", "waiting": "waiting", "blocked": "blocked"}.get(
        state
    )
    if reason in review_flow.STOPPED and dropped:
        reason = "dropped"
    task = TeamTask(
        n=n,
        member=f"Member {n}",
        title=f"Part {n}",
        brief="Read.",
        done_when="Read",
        tools=["read_file"],
        not_started=reason,
        run_id=None if reason else uuid.uuid4(),
        model=model,
        side="out" if online else "private",
        after=list(after),
        continues_n=parent,
        token_cap=20000,
        assign_key=f"1:{n}",
        text_hash="h",
        dropped_at=datetime.now(UTC) if dropped == "lead" else None,
        dropped_why="Covered" if dropped == "lead" else None,
        selection={"revision_arrival": 2} if revised else None,
    )
    if reason or state == "gone":
        return TaskView(task, None)
    status, outcome = {
        "done": ("completed", "completed"),
        "working": ("running", None),
        "queued": ("pending", None),
        "failed": ("failed", "errored"),
        "partial_cap": ("failed", "incomplete_no_terminal"),
        "could_not_finish": ("completed", "incomplete_blocked"),
        "cancelled": ("cancelled", None),
    }[state]
    run = Subtask(
        id=task.run_id,
        task=task.title,
        status=status,
        final_outcome=outcome,
        model=model,
        metadata_={"partial_cap": state == "partial_cap"},
    )
    return TaskView(task, run)


async def session(runner, tmp_path, views, review_on=True):
    w = await world(runner, tmp_path)
    w.env.settings._goal_review_enabled = review_on
    w.env.settings._worker_models = ALL
    async with w.db.session() as s:
        for v in views:
            v.task.agent_id, v.task.goal_id, v.task.session_id, v.task.root_id = w.agent, w.goal.id, w.row.id, w.root.id
            s.add(v.task)
            if v.run:
                v.run.agent_id = w.agent
                s.add(v.run)
        await s.commit()
    return w


@pytest.mark.parametrize(
    "views, continued, expected",
    [
        ([view(1, "failed"), view(2, "cancelled", 1, model=OPUS)], 2, SONNET),
        ([view(1, "cancelled", model=OPUS)], 1, None),
        ([view(1)], 1, None),
        ([view(1, "failed"), view(2, "done", 1)], 2, None),
        (
            [
                view(1, "failed", model=OPUS),
                view(2, "done", 1),
                view(3, "failed", 2, model=HAIKU),
                view(4, "cancelled", 3),
            ],
            4,
            HAIKU,
        ),
        ([view(1), view(2, "failed", 1)], 1, SONNET),
        ([view(1, "failed", model=HAIKU), view(2, "failed", 1), view(3, "failed", 2, model=HAIKU)], 3, SONNET),
        ([view(1, "failed", model=HAIKU), view(2, "failed", 1), view(3, "failed", 2, model=HAIKU)], 1, SONNET),
        ([view(1, "failed", model=HAIKU), view(2, "done", 1)], 1, HAIKU),
        ([view(1, "partial_cap")], 1, SONNET),
        (
            [view(1, "failed", model=HAIKU), view(2, "failed", 1, model=OPUS), view(3, "failed", 1, model=HAIKU)],
            3,
            OPUS,
        ),
        (
            [
                view(1, "failed", model=HAIKU),
                view(2, "done", 1),
                view(3, "failed", 2, model=OPUS),
                view(4, "failed", 1, model=HAIKU),
            ],
            4,
            OPUS,
        ),
        ([view(1), view(2, "failed", 1, model=OPUS), view(3, "failed", 1, model=HAIKU)], 3, HAIKU),
        ([view(1, "failed"), view(2, "stopped_once")], 1, SONNET),
        ([view(1, "stopped_once"), view(2, "failed", 1, model=OPUS)], 1, OPUS),
    ],
)
def test_failure_floor(views, continued, expected):
    assert team_tools._highest_failure(review_flow.TaskHistory(views), continued) == expected


@pytest.mark.parametrize(
    "allowed, pick, floor, override, stored, expected",
    [
        (ALL, SONNET, SONNET, None, None, (OPUS, "escalated")),
        (ALL, SONNET, SONNET, None, None, (OPUS, "escalated")),
        ((SONNET, OPUS), SONNET, SONNET, None, None, (OPUS, "escalated")),
        ((SONNET, OPUS), SONNET, None, None, None, (SONNET, "difficulty")),
        (ALL, SONNET, SONNET, ("explicit", HAIKU), None, (HAIKU, "explicit")),
        (ALL, SONNET, SONNET, ("type", HAIKU), None, (HAIKU, "type")),
        ((SONNET, OPUS), SONNET, OPUS, None, None, (OPUS, "escalated")),
        (ALL, OPUS, HAIKU, None, None, (OPUS, "difficulty")),
        ((HAIKU, OPUS), HAIKU, HAIKU, None, None, (OPUS, "escalated")),
        ((HAIKU, SONNET), SONNET, SONNET, None, None, (SONNET, "difficulty")),
        (ALL, SONNET, SONNET, None, (HAIKU, "explicit"), (OPUS, "escalated")),
        (ALL, SONNET, SONNET, None, (HAIKU, "type"), (OPUS, "escalated")),
        (ALL, SONNET, None, None, (OPUS, "explicit"), (OPUS, "explicit")),
        (ALL, HAIKU, HAIKU, None, (SONNET, "type"), (SONNET, "type")),
        (ALL, OPUS, HAIKU, None, (SONNET, "escalated"), (OPUS, "difficulty")),
        (ALL, HAIKU, HAIKU, None, (SONNET, "escalated"), (SONNET, "escalated")),
        (ALL, HAIKU, HAIKU, ("explicit", HAIKU), (SONNET, "escalated"), (HAIKU, "explicit")),
        (ALL, HAIKU, None, None, (SONNET, "difficulty"), (SONNET, "escalated")),
    ],
)
def test_model_source(allowed, pick, floor, override, stored, expected):
    settings = SimpleNamespace(worker_models=allowed, background_model=pick)
    explicit = override[1] if override and override[0] == "explicit" else None
    typed = override[1] if override and override[0] == "type" else None
    previous = TeamTask(model=stored[0], model_source=stored[1]) if stored else None
    assert team_tools._pick_model(settings, "standard", explicit, typed, floor, previous) == expected


PLAIN = {"pending": [], "blocked_by": None, "dropped": False, "replaced_by": None, "asked": False}


@pytest.mark.parametrize(
    ("views", "n", "shown"),
    [
        ([view(1), view(2, "failed")], 2, {}),
        ([view(1), view(2, "working"), view(3, "waiting", after=(1, 2))], 3, {"pending": [2]}),
        ([view(1, "waiting"), view(2, "waiting", after=(1,))], 2, {"pending": [1]}),
        ([view(1), view(2, "waiting", after=(1,))], 2, {}),  # ready, and waits for room
        ([view(1), view(2, "failed"), view(3, "blocked", after=(1, 2))], 3, {"blocked_by": 2}),
        ([view(1, "cancelled"), view(2, "blocked", after=(1,)), view(3, "blocked", after=(2,))], 3, {"blocked_by": 2}),
        ([view(1), view(2, "blocked", after=(1,))], 2, {}),  # its start was refused, or its session ended
        ([view(1, "stopped_once"), view(2, "working", 1)], 1, {"replaced_by": 2}),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "failed", 2), view(4, "waiting", 3)],
            2,
            {"blocked_by": 1, "replaced_by": 4},
        ),
        ([view(1, "stopped_twice", dropped="lead"), view(2, "failed", 1)], 1, {"dropped": True}),
        ([view(1, "failed", dropped="lead"), view(2, "done", 1)], 1, {"dropped": True, "replaced_by": 2}),
        ([view(1, "failed"), view(2, "done", 1)], 1, {}),  # it ran: its own state says how it ended
    ],
)
def test_what_the_screen_is_told_of_a_task(views, n, shown):
    assert team_view.standing(views)[n - 1] == {**PLAIN, **shown}


def test_a_task_is_asked_about_only_with_the_text_the_owner_was_shown():
    views = [view(1, "stopped_twice"), view(2, "stopped_twice"), view(3)]
    asked = {(1, "h"), (2, "another text"), (3, "h")}
    assert [row["asked"] for row in team_view.standing(views, asked)] == [True, False, False]


def test_waiting_on_a_done_parent_is_not_a_follow_up():
    history = review_flow.TaskHistory([view(1), view(2, "working", 1, after=(1,))])
    assert not history.follow_up(history.by_n[2].task)


@pytest.mark.parametrize(
    "views, call, expected",
    [
        ([view(1, "failed"), view(2, "stopped_once")], {"task": 2, "continues": 1}, (2, 1, (), "")),
        ([view(1, "failed"), view(2, "stopped_once", 1)], {"task": 2}, (2, 1, (), "")),
        ([view(1, "failed"), view(2, "failed", 1)], {"task": 1}, (None, 2, (), "")),
        (
            [view(1, "failed"), view(2, "failed"), view(3, "blocked", 1, after=(2,))],
            {"task": 1},
            (
                None,
                1,
                (),
                "task 3 was blocked and skipped; its inputs (2) are not taken; drop it with task_drop(task=3).",
            ),
        ),
        (
            [view(1, "failed"), view(2, "failed"), view(3, "blocked", 1, after=(2,))],
            {"task": 1, "review_on": False},
            (None, 1, (), "task 3 was blocked and skipped; its inputs (2) are not taken."),
        ),
        (
            [view(1, "failed"), view(2, "failed"), view(3, "blocked", 1, after=(2,), dropped="lead")],
            {"task": 1},
            (None, 1, (), ""),
        ),
        ([view(1, "failed"), view(2, "stopped_twice", 1, dropped="harness")], {"task": 1}, (None, 1, (), "")),
        ([view(1), view(2, "failed", after=(1,))], {"task": 2}, (None, 2, (1,), "It takes the result of task 1.")),
        (
            [view(1), view(2, "failed", after=(1,))],
            {"continues": 2, "after": None},
            (None, 2, (1,), "It takes the result of task 1."),
        ),
        (
            [view(1), view(2, "failed", after=(1,))],
            {"continues": 2, "after": []},
            (None, 2, (), "It takes no results; task 2 came after task 1."),
        ),
        ([view(1), view(2, "failed", after=(1,)), view(3)], {"continues": 2, "after": [3]}, (None, 2, (3,), "")),
        ([view(1)], {"continues": 1}, (None, 1, (), "")),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,))],
            {"continues": 2, "after": []},
            (None, 2, (), "It takes no results; task 2 came after task 1."),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "done", 1)],
            {"continues": 2},
            (None, 2, (3,), "It takes the result of task 3."),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "failed", 1), view(4, "done", 3)],
            {"continues": 2},
            (None, 2, (4,), "It takes the result of task 4."),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "done", 1), view(4, "done", 1)],
            {"continues": 2},
            (None, 2, (3, 4), "It takes the results of tasks 3 and 4."),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "done", 1), view(4, "working", 1)],
            {"continues": 2},
            (None, 2, (3, 4), "It takes the results of tasks 3 and 4."),
        ),
        (
            [
                view(1, "failed"),
                view(2, "blocked", after=(1,)),
                view(3, "failed", 1),
                view(4, "done", 1),
                view(5, "done", 3),
            ],
            {"continues": 2},
            (None, 2, (4, 5), "It takes the results of tasks 4 and 5."),
        ),
        (
            [
                view(1, "failed"),
                view(2, "blocked", after=(1,)),
                view(3, "done", 1),
                view(4, "failed", 1, dropped="lead"),
            ],
            {"continues": 2},
            (None, 2, (3,), "It takes the result of task 3."),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "working", 1)],
            {"continues": 2},
            (None, 2, (3,), "It takes the result of task 3."),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "working"), view(4, "waiting", 1, after=(3,))],
            {"continues": 2},
            (None, 2, (4,), "It takes the result of task 4."),
        ),
        (
            [view(1, "failed", dropped="lead"), view(2, "blocked", after=(1,)), view(3, "done", 1)],
            {"continues": 2},
            (None, 2, (3,), "It takes the result of task 3."),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "done", 1), view(4), view(5, "done", 3)],
            {"continues": 2},
            (None, 2, (3,), "It takes the result of task 3."),
        ),
        (
            [view(1, "failed"), view(2, "failed", 1, after=(1,)), view(3, "done", 2), view(4, "done", 1)],
            {"continues": 2, "after": None},
            (None, 2, (4,), "It takes the result of task 4."),
        ),
        (
            [
                view(1, "failed", online=True),
                view(2, "blocked", after=(1,), online=True),
                view(3, "done", 1, online=True),
            ],
            {"continues": 2, "after": None, "tools": ["web_search"]},
            (None, 2, (3,), "It takes the result of task 3."),
        ),
        (
            [view(1), view(2), view(3), view(4, "failed", after=(1, 2, 3))],
            {"continues": 4},
            (None, 4, (1, 2, 3), "It takes the results of tasks 1, 2 and 3."),
        ),
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,)), view(3, "done", 1)],
            {"continues": 2},
            (None, 2, (3,), "It takes the result of task 3."),
        ),
    ],
)
@pytest.mark.postgres_only
async def test_assignment(runner_env, tmp_path, views, call, expected):  # noqa: F811
    w = await session(runner_env, tmp_path, views, call.get("review_on", True))
    turn = tools(w, arrival_n=2)
    asked = await turn._asked({**PRIVATE, **{k: v for k, v in call.items() if k != "review_on"}})
    assert not isinstance(asked, str), asked
    assert (asked.retry, asked.continues, asked.after, asked.note) == expected
    if asked.retry == 2 and call.get("continues") == 1:
        assert (asked.model, asked.model_source) == (OPUS, "escalated")


@pytest.mark.parametrize(
    "views, call, error, parts, absent",
    [
        (
            [view(1, "failed"), view(2, "done", 1), view(3, "failed", 2)],
            {"task": 1},
            False,
            (
                "Task 1 was already redone as task 2, which is done. Nothing new was started.\ntask "
                "3 is failed: redo it with continues, or drop it with task_drop(task=3, why=...)",
            ),
            (),
        ),
        ([view(1), view(2, "failed", 1)], {"task": 1}, False, ("Task 1,", "already given out"), ()),
        ([view(1, "working")], {"task": 1}, False, ("Task 1,", "already given out"), ()),
        (
            [view(1, "failed", revised=True), view(2, "failed", 1)],
            {"task": 1},
            False,
            ("Task 1,", "already given out"),
            (),
        ),
        ([view(1, "failed"), view(2, "working", 1)], {"task": 1}, False, ("Task 2", "already given out"), ("redone",)),
        (
            [view(1, "failed"), view(2, "done", 1)],
            {"task": 1},
            False,
            ("Task 1 was already redone as task 2, which is done. Nothing new was started.",),
            (),
        ),
        ([view(1, "failed"), view(2, "done", 1)], {"task": 1}, False, ("already redone as task 2",), ()),
        (
            [view(1, "failed"), view(2, "failed", 1), view(3, "done", 1)],
            {"task": 1},
            False,
            ("already redone as task 3", "task 2", "failed"),
            (),
        ),
        (
            [view(1, "failed"), view(2, "failed", 1), view(3, "done", 1), view(4, "done", 2)],
            {"task": 1},
            False,
            ("already redone as task 4",),
            ("failed",),
        ),
        (
            [view(1, "failed"), view(2, "working"), view(3, "waiting", 1, after=(2,))],
            {"task": 1},
            False,
            ("Task 3,", "already given out"),
            (),
        ),
        (
            [view(1, "failed"), view(2, "working"), view(3, "waiting", 1, after=(2,))],
            {"task": 1},
            False,
            ("Task 3", "already given out"),
            (),
        ),
        (
            [view(1, "failed"), view(2, "queued", 1), view(3, "failed", 1)],
            {"task": 1},
            False,
            ("Task 2", "already given out", "task 3 is failed"),
            (),
        ),
        ([view(1, "stopped_once"), view(2, "working", 1)], {"task": 1}, False, ("Task 2,", "already given out"), ()),
        ([view(1, "failed"), view(2, "cancelled", 1)], {"task": 1}, False, ("Task 2,", "already given out"), ()),
        ([view(1, "could_not_finish")], {"task": 1}, False, ("Task 1,", "already given out"), ()),
        (
            [view(1, "failed"), view(2, "stopped_once", 1)],
            {"task": 1},
            False,
            ("Task 2,", "was not started", "task=2"),
            (),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,))],
            {"task": 2},
            True,
            ("a task it waited for did not finish",),
            (),
        ),
        (
            [view(1, "working"), view(2, "waiting", after=(1,))],
            {"task": 2},
            True,
            ("waits for other tasks and starts by itself",),
            (),
        ),
        ([view(1, "stopped_twice")], {"task": 1}, True, ("details were found in it twice",), ()),
        (
            [view(1, "stopped_once"), view(2)],
            {"task": 1, "continues": 2},
            True,
            ("task 1 can only continue a task that came before it",),
            (),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,))],
            {"continues": 2},
            True,
            ("task 1 failed and has no redo", "after"),
            (),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "done", 1), view(4, "failed", 1)],
            {"continues": 2},
            True,
            ("task 4 failed and has no redo", "use continues with your own after"),
            (),
        ),
        (
            [
                view(1, "failed"),
                view(2, "blocked", after=(1,)),
                view(3, "done", 1),
                view(4, "done", 1),
                view(5, "done", 1),
                view(6, "done", 1),
                view(7, "done", 1),
            ],
            {"continues": 2},
            True,
            ("at most 4",),
            (),
        ),
        (
            [view(1, "failed"), view(2, "blocked", 1, after=(1,)), view(3, "done", 2)],
            {"continues": 2},
            True,
            ("task 1 failed and has no redo",),
            (),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "done", 1), view(4, "stopped_once", 1)],
            {"continues": 2},
            True,
            (
                "task 1's redo history is not a plain chain; give your own after (continues=2 with "
                "your own after): task 3 is done, task 4 was stopped",
            ),
            (),
        ),
        (
            [
                view(1, "failed"),
                view(2, "blocked", after=(1,)),
                view(3, "failed", 1, dropped="lead"),
                view(4, "done", 3),
            ],
            {"continues": 2},
            True,
            ("task 1's redo history is not a plain chain; give your own after", "task 3 was dropped", "task 4 is done"),
            (),
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "blocked", 1, after=(1,)), view(4, "done", 3)],
            {"continues": 2},
            True,
            ("task 1's redo history is not a plain chain; give your own after", "task 3 was blocked"),
            (),
        ),
        (
            [
                view(1, "failed"),
                view(2, "failed", after=(1,)),
                view(3, "done", 1),
                view(4, "stopped_once", 1),
                view(5, "failed", 2, after=(1,)),
            ],
            {"task": 2},
            True,
            ("not a plain chain", "continues=5 with your own after"),
            (),
        ),
        (
            [view(1, "failed", online=True), view(2, "blocked", after=(1,), online=True), view(3, "done", 1)],
            {"continues": 2, "after": None, "tools": ["web_search"]},
            True,
            ("task 3 does not go online", "use continues=2 with your own after, of tasks that go online"),
            (),
        ),
        (
            [view(1, "failed"), view(2)],
            {"continues": 2, "after": [1]},
            True,
            ("task 1 failed, so no task can wait for it",),
            (),
        ),
        (
            [view(1, "stopped_once", dropped="lead")],
            {"task": 1},
            True,
            ("task 1 was dropped", "you dropped it", "Give its work out as a new task"),
            ("member",),
        ),
        (
            [view(1, "stopped_twice", dropped="harness")],
            {"task": 1},
            True,
            ("task 1 was dropped", "its member was given other work", "Give its work out as a new task"),
            (),
        ),
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,))],
            {"task": 2},
            True,
            (
                "task 1 failed, so no task can wait for it: first redo task 1 with continues=1, then "
                "this one with continues=2, or drop it with task_drop(task=2)",
            ),
            (),
        ),
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,))],
            {"task": 2, "review_on": False},
            True,
            (
                "task 1 failed, so no task can wait for it: first redo task 1 with continues=1, then "
                "this one with continues=2",
            ),
            (),
        ),
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,)), view(3, "stopped_once", 1)],
            {"task": 2},
            True,
            ("task 1 failed, so no task can wait for it: redo it with continues=2 and your own after",),
            (),
        ),
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,)), view(3, "done", 1)],
            {"task": 2},
            True,
            ("task 1 failed, so no task can wait for it: redo it with continues=2, or drop it with task_drop(task=2)",),
            (),
        ),
        (
            [
                view(1, "failed"),
                view(2, "stopped_once", after=(1,)),
                view(3, "done", 1),
                view(4, "working", 2, after=(3,)),
            ],
            {"task": 2},
            False,
            ("Task 4,", "already given out"),
            (),
        ),
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,))],
            {"continues": 2},
            True,
            ("task 1 failed and has no redo", "first redo task 1 with continues=1", "task_drop(task=2)"),
            (),
        ),
        (
            [view(1, "stopped_twice", revised=True)],
            {"task": 1},
            True,
            ("task 1 will not be started: details were found in it twice. Find another way",),
            (),
        ),
    ],
)
@pytest.mark.postgres_only
async def test_no_new_assignment(runner_env, tmp_path, views, call, error, parts, absent):  # noqa: F811
    w = await session(runner_env, tmp_path, views, call.get("review_on", True))
    said, refused = await assign(w, on=tools(w, arrival_n=2), **{k: v for k, v in call.items() if k != "review_on"})
    assert refused == error, said
    assert all(p in said for p in parts) and not any(p in said for p in absent), said


@pytest.mark.parametrize(
    "stored, verb, expected",
    [
        ([("2:1:continues:1", 1, [])], ("continues", 1), "2:1:continues:1"),
        ([("2:1:continues:1", 1, [])], ("task", 1), None),
        ([("2:1:task:1", 1, [])], ("task", 2), None),
        ([("2:1", None, [])], None, "2:1"),
        ([("2:1", 1, [])], ("continues", 1), "2:1"),
        ([("2:1", 1, [{"model": SONNET}])], ("task", 1), None),
        ([("2:1", 1, [{"model": SONNET}])], ("continues", 1), None),
        ([("2:1", 1, []), ("2:1:continues:1", 1, [])], ("continues", 1), "2:1:continues:1"),
        ([("2:1", 1, [])], ("task", 1), None),
        ([("2:1:task:1", 1, [])], None, None),
    ],
)
@pytest.mark.postgres_only
async def test_replay(runner_env, tmp_path, stored, verb, expected):  # noqa: F811
    w = await world(runner_env, tmp_path)
    async with w.db.session() as s:
        for n, (key, parent, rounds) in enumerate(stored, 2):
            s.add(team_task(w, w.goal, w.row, uuid.uuid4(), n, assign_key=key, continues_n=parent, rounds=rounds))
        await s.flush()
        match = await tools(w, arrival_n=2)._replay(s, None, verb)
        assert (match.assign_key if match else None) == expected


@pytest.mark.parametrize(
    "task, review_on, expected, refused",
    [
        (view(1, "stopped_once"), True, "is dropped:", False),
        (view(1, "stopped_twice"), True, "is dropped:", False),
        (view(1, "blocked"), True, "is dropped:", False),
        (view(1, "failed"), True, "is dropped:", False),
        (view(1, "partial_cap"), True, "is dropped:", False),
        (view(1, "gone"), True, "is dropped:", False),
        (view(1, "cancelled"), True, "is dropped:", False),
        (view(1, "could_not_finish"), True, "is dropped:", False),
        (view(1, "queued"), True, "task 1 is queued: only a task that ended without its work", True),
        (view(1, "working"), True, "only a task that ended without its work", True),
        (view(1, "waiting"), True, "only a task that ended without its work", True),
        (view(1), True, "only a task that ended without its work", True),
        (view(1, "stopped_twice", dropped="harness"), True, "dropped already", False),
        (view(1, "stopped_once"), False, "switched off", True),
    ],
)
@pytest.mark.postgres_only
async def test_drop(runner_env, tmp_path, task, review_on, expected, refused):  # noqa: F811
    w = await session(runner_env, tmp_path, [task], review_on)
    said, error = await tools(w).task_drop(task=1, why="Already covered.")
    assert error == refused and expected in said, said


@pytest.mark.parametrize(
    "task, parts, absent",
    [
        (
            view(1, "stopped_twice", dropped="lead"),
            ("task 1 was dropped", "you dropped it", "the request is withdrawn"),
            ("member",),
        ),
        (
            view(1, "stopped_twice", dropped="harness"),
            ("was dropped", "its member was given other work", "the request is withdrawn"),
            (),
        ),
    ],
)
@pytest.mark.postgres_only
async def test_yes_after_drop(runner_env, tmp_path, task, parts, absent):  # noqa: F811
    w = await session(runner_env, tmp_path, [task])
    said, started = await tools(w).start_asked({"task": 1, "text_hash": "h"})
    assert not started and all(p in said for p in parts) and not any(p in said for p in absent), said


@pytest.mark.parametrize(
    "views, n, review_on, expected",
    [
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,))],
            2,
            True,
            "task 2 was not started: the check stopped it: first redo task 1 with continues=1, then "
            "this one with continues=2, or drop it with task_drop(task=2)",
        ),
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,))],
            2,
            False,
            "task 2 was not started: the check stopped it: first redo task 1 with continues=1, then "
            "this one with continues=2",
        ),
        ([view(1), view(2, "stopped_once", after=(1,))], 2, True, "task 2 was not started: the check stopped it"),
        ([view(1, "stopped_once", dropped="lead")], 1, True, None),
        ([view(1, "failed"), view(2, "working", 1)], 1, True, "task 1 is failed: its redo, task 2, is working"),
        ([view(1, "failed"), view(2, "working", 1)], 2, True, "task 2 is working"),
        (
            [view(1, "failed")],
            1,
            True,
            "task 1 is failed: redo it with continues, or drop it with task_drop(task=1, why=...)",
        ),
        ([view(1, "failed")], 1, False, "task 1 is failed: redo it with continues"),
        (
            [view(1, "failed"), view(2, "failed", 1)],
            1,
            True,
            "task 1 is failed: redo it with continues, or drop it with task_drop(task=1, why=...)",
        ),
        (
            [view(1, "failed"), view(2, "failed", 1)],
            2,
            True,
            "task 2 is failed: redo it with continues, or drop it with task_drop(task=2, why=...)",
        ),
        ([view(1, "failed"), view(2, "failed", 1), view(3, "done", 2)], 1, True, None),
        (
            [view(1, "cancelled"), view(2, "failed", 1), view(3, "waiting", 2)],
            1,
            True,
            "task 1 is cancelled: its redo, task 3, is waiting",
        ),
        (
            [view(1, "failed"), view(2, "failed", 1, dropped="lead"), view(3, "done", 2)],
            1,
            True,
            "task 1 is failed: its redo, task 3, is done; drop this one with task_drop(task=1, why=...)",
        ),
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,)), view(3, "done", 1), view(4, "working", 2)],
            2,
            True,
            "task 2 was not started: the check stopped it: its redo, task 4, is working",
        ),
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,)), view(3, "done", 1), view(4, "done", 2)],
            2,
            True,
            "task 2 was not started: the check stopped it: its redo, task 4, is done; drop this one "
            "with task_drop(task=2, why=...)",
        ),
        (
            [view(1, "failed"), view(2, "stopped_once", after=(1,)), view(3, "done", 1), view(4, "done", 2)],
            2,
            False,
            "task 2 was not started: the check stopped it: its redo, task 4, is done",
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,)), view(3, "done", 1), view(4, "working", 2)],
            2,
            True,
            "task 2 was never started, as a task it came after did not finish: its redo, task 4, is working",
        ),
        (
            [view(1, "failed"), view(2, "stopped_twice", after=(1,))],
            2,
            True,
            "task 2 was not started: the check stopped it: drop it with task_drop(task=2, why=...)",
        ),
        (
            [view(1, "failed"), view(2, "blocked", after=(1,))],
            2,
            True,
            "task 2 was never started, as a task it came after did not finish: redo it with "
            "continues, or drop it with task_drop(task=2, why=...)",
        ),
        (
            [view(1, "working"), view(2, "waiting", after=(1,))],
            2,
            True,
            "task 2 is waiting for the tasks it comes after",
        ),
    ],
)
def test_unready(views, n, review_on, expected):
    lines = review_flow.unready([(1, v) for v in views], 1, review_on=review_on)
    assert [line for line in lines if line.startswith(f"task {n} ")] == ([] if expected is None else [expected])
