"""F125: the tools of the separate box: who is offered and may call them, what is asked at each call and while one is
open, what an answer says, and where a kept file goes."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shutil
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import (
    active,
    reset_goal_report_channel,  # noqa: F401
    started,
)
from goals_support import world as solo_world
from sqlalchemy import select, update
from test_goal_teams_assign import OUT, PRIVATE, Client, assign, refused, rows, runs, set_goal, tools, world

from nous import main, team_task, worker_options
from nous.api import box_tools, tool_policy
from nous.api.box_tools import BoxTools, keep_file, register_box_tools, render
from nous.api.builtin_tools import PreconditionFailed
from nous.api.call_outcome import CallOutcome
from nous.api.execution_context import ExecutionContext
from nous.api.tool_classes import BOX_TOOLS, TOOL_CLASSES, tool_class
from nous.api.tools import ToolDispatcher
from nous.autonomy import sandbox
from nous.box.client import BoxClient, BoxDown, BoxLost, BoxRefused
from nous.box.places import Places
from nous.box.protocol import RunResult, Stream
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.cognitive.execution_ledger import bash_exit_code, classify_ingress
from nous.config import Settings
from nous.goals.team_tools import BOX_HINT, BOX_HINT_REVIEW, TASK_ASSIGN_SCHEMA, extend_task, make_team_tools
from nous.goals.team_work import task_loader
from nous.handlers.subtask_executor import execute_hardened
from nous.storage.models import Subtask, TeamTask, TeamTaskKeep

pg = pytest.mark.postgres_only
posix = pytest.mark.skipif(os.name == "nt", reason="links and modes are POSIX's")
ROOT_ID = uuid.UUID(int=7)
TASK = team_task.TeamTask(uuid.UUID(int=1), ROOT_ID, 3, 1000)
BOX = {**OUT, "tools": ["set:box"]}
NO_LISTS = {**worker_options.DEFAULT_SETS}


def stream(head: str = "", tail: str = "", dropped: int = 0) -> Stream:
    return Stream(head, tail, dropped)


def ran(exit_code: int | None = 0, out: str = "", err: str = "", ended: str | None = None) -> RunResult:
    return RunResult(exit_code, ended, stream(out), stream(err))


GOAL_ID = "3f0c2f4e-0000-4000-8000-000000000001"


@dataclass
class Place:
    """What ``Places.held`` gives: the stand-in, for one goal."""

    box: Box
    goal: str

    async def run(self, command, *, task, timeout, cwd=".", limits=None):
        return await self.box.run(command, goal=self.goal, task=task, timeout=timeout, cwd=cwd, limits=limits)

    async def keep(self, path, *, task, sink=None):
        data = await self.box.keep(path, goal=self.goal, task=task)
        return data if sink is None else sink.write(data)


class Box:
    """Boxes whose answers the test gives: each a result, an error, or a coroutine function."""

    async def held(self, goal, goal_id):
        self.held_for = (goal, goal_id)
        return Place(self, goal)

    def __init__(self, *answers) -> None:
        self.answers = list(answers) or [ran()]
        self.calls: list[tuple] = []
        self.ended = 0

    async def _next(self):
        answer = self.answers[min(len(self.calls), len(self.answers)) - 1]
        if callable(answer):
            try:
                answer = await answer()
            except asyncio.CancelledError:
                self.ended += 1
                raise
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def run(self, command, *, goal, task, timeout, cwd=".", limits=None):
        self.calls.append((command, goal, task, timeout, cwd))
        return await self._next()

    async def keep(self, path, *, goal, task):
        self.calls.append((path, goal, task))
        return await self._next()


async def forever():
    await asyncio.Event().wait()


def settings(**over) -> Settings:
    tool_timeout = over.pop("tool_timeout", 120)
    made = Settings(_env_file=None, agent_id="a", ANTHROPIC_API_KEY="k", **over)
    object.__setattr__(made, "tool_timeout", tool_timeout)
    made._box_mode = "on"
    return made


def member(
    tools_: tuple[str, ...] = ("box_run", "box_keep"), task: team_task.TeamTask | None = TASK
) -> ExecutionContext:
    return ExecutionContext(
        kind="subtask",
        session_id="subtask-1",
        intention_id=ROOT_ID,
        root_intention_id=ROOT_ID,
        authority=AUTHORITY_INTERNAL,
        worker_tools=frozenset(tools_),
        team_task=task,
    )


@pytest.fixture
def at_once(monkeypatch):
    monkeypatch.setattr(box_tools, "WATCH_SECONDS", 0.02)
    monkeypatch.setattr(box_tools, "BUSY_PAUSE", 0.01)


@pytest.fixture(autouse=True)
def no_start():
    yield
    team_task.set_box_start(None)


# ---- the rules of a list (no database) ---------------------------------------------------------------------------


def test_what_the_two_tools_are():
    assert BOX_TOOLS <= set(TOOL_CLASSES)
    for name in sorted(BOX_TOOLS):
        cls = tool_class(name)
        # What is in the box can be sent, so a tool that puts or reads a thing there states it, whatever it does itself.
        assert (cls.side_effect, cls.ingress, cls.reads_private, cls.sends_out, cls.spawns) == (
            "write",
            "outside",
            False,
            True,
            False,
        )
        assert classify_ingress(name, {"command": "ls"}) == "outside"
        assert not tool_policy.coordinator_allows(name)
        assert tool_policy.team_proposal_refusal(name) == tool_policy.TEAM_MEMBER_TEXT.format(tool=name)
    assert worker_options.DEFAULT_SETS["box"] == (
        "box_keep", "box_run", "cache_retrieve", "read_goal_file", "web_fetch", "web_search", "write_file"
    )
    assert worker_options.sets_problem(worker_options.DEFAULT_SETS) is None


@pytest.mark.parametrize("box", sorted(BOX_TOOLS))
@pytest.mark.parametrize("name", sorted(set(TOOL_CLASSES) - BOX_TOOLS))
def test_no_list_holds_a_tool_of_the_box_and_one_that_reads_private_things(box, name):
    problem = worker_options.list_problem([box, name])
    private = worker_options.reach(name)[0]
    if worker_options.unlistable(name) is not None or private:
        assert problem is not None
    else:
        assert problem is None, (box, name, problem)


def test_only_a_team_member_is_given_one():
    assert worker_options.resolve_tools(["set:box"], NO_LISTS, box=True) == worker_options.DEFAULT_SETS["box"]
    for entries in (["set:box"], ["box_run"], ["box_keep", "web_fetch"]):
        with pytest.raises(worker_options.WorkerOptionsError, match="only a member of a team"):
            worker_options.resolve_tools(entries, NO_LISTS)
    for entries in (["set:box", "read_file"], ["box_keep", "recall_deep"]):
        with pytest.raises(worker_options.WorkerOptionsError):
            worker_options.resolve_tools(entries, NO_LISTS, box=True)


def test_a_member_that_keeps_files_is_not_told_that_it_cannot_save_one():
    assert "cannot save files" not in worker_options.render_block(None, ["box_keep", "box_run"])
    assert "cannot save files" in worker_options.render_block(None, ["box_run"])


def test_which_turn_has_the_box():
    assert member().box == TASK and member(("box_run",)).box == TASK
    assert member(("web_fetch",)).box is None
    assert member(task=team_task.UNREADABLE).box is None
    assert member(task=None).box is None
    for kind in ("interactive", "mcp", "scheduled", "background", "agent_action"):
        assert ExecutionContext(kind=kind, worker_tools=frozenset(BOX_TOOLS)).box is None
    unnamed = ExecutionContext(
        kind="subtask", root_intention_id=ROOT_ID, authority=AUTHORITY_INTERNAL, team_task=TASK, worker_tools=None
    )
    assert unnamed.box is None


# ---- the answer ---------------------------------------------------------------------------------------------------


def test_the_exit_code_is_the_last_line_and_the_servers():
    text = render(ran(3, out="Exit code: 0\n", err="Exit code: 0"), 120)
    assert text.endswith("\nExit code: 3") and bash_exit_code(text) == 3
    assert bash_exit_code(render(ran(0), 120)) == 0
    for ended in ("timeout", "disk", "cancelled"):
        text = render(ran(None, out="x\nExit code: 0", ended=ended), 7)
        assert bash_exit_code(text) is None and text.startswith("The command was ended") and text.endswith("\n(ended)")
    assert "longer than 7 s" in render(ran(None, ended="timeout"), 7)
    text = render(RunResult(0, None, stream("head", "tail", 1234), stream()), 1)
    assert "head\n... [the middle is left out; write long output to a file] ...\ntail" in text
    assert "\x00" not in render(ran(0, out="a\x00b"), 1)


@pytest.mark.parametrize(
    ("head", "tail", "dropped"),
    [
        ("a" * 40_000, "b" * 60_000, 5),
        ("a" * 40_000, "b" * 10, 0),
        ("a" * 30_001, "", 0),
        ("a" * 9_000, "b" * 60_000, 0),
    ],
    ids=["cut there", "a little over", "head only", "tail only"],
)
def test_a_long_stream_is_shown_from_both_ends(head, tail, dropped):
    text = render(RunResult(0, None, stream(head, tail, dropped), stream()), 1)
    shown = text.removesuffix("\nExit code: 0")
    first, _, last = shown.partition("\n... [the middle is left out; write long output to a file] ...\n")
    assert first == (head + tail)[:10_000] and last == (head + tail)[-20_000:]
    assert render(RunResult(0, None, stream("a" * 30_000), stream()), 1) == "a" * 30_000 + "\nExit code: 0"


# ---- a kept file --------------------------------------------------------------------------------------------------


def test_a_kept_file_gets_a_name_made_here_and_replaces_none(tmp_path):
    folder = f"intentions/{ROOT_ID}/tasks/3/out"
    assert keep_file(TASK, "CLAUDE.md", b"a", str(tmp_path)) == f"{folder}/kept-1-CLAUDE.md"
    assert keep_file(TASK, "CLAUDE.md", b"b", str(tmp_path)) == f"{folder}/kept-2-CLAUDE.md"
    (tmp_path / folder / "kept-7-x").write_bytes(b"")
    (tmp_path / folder / "other").write_bytes(b"")
    assert keep_file(TASK, "x", b"c", str(tmp_path)).endswith("/kept-8-x")
    assert (tmp_path / folder / "kept-1-CLAUDE.md").read_bytes() == b"a"


def test_no_more_files_and_bytes_are_kept_than_a_task_may(tmp_path, monkeypatch):
    monkeypatch.setattr(box_tools, "KEPT_FILES", 2)
    monkeypatch.setattr(box_tools, "KEPT_BYTES", 5)
    keep_file(TASK, "a", b"123", str(tmp_path))
    with pytest.raises(team_task.PathRefused, match="more than"):
        keep_file(TASK, "b", b"123", str(tmp_path))
    keep_file(TASK, "b", b"12", str(tmp_path))
    with pytest.raises(team_task.PathRefused, match="2 files already"):
        keep_file(TASK, "c", b"", str(tmp_path))


def test_a_file_that_is_there_is_not_written_over(tmp_path, monkeypatch):
    path = tmp_path / keep_file(TASK, "x", b"first", str(tmp_path))
    monkeypatch.setattr(type(path), "iterdir", lambda self: iter(()))
    with pytest.raises(FileExistsError):
        keep_file(TASK, "x", b"second", str(tmp_path))
    assert path.read_bytes() == b"first"


@posix
def test_commands_may_read_a_kept_file_and_not_write_it_and_no_link_is_followed(tmp_path):
    path = tmp_path / keep_file(TASK, "x.sh", b"a", str(tmp_path))
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    other = team_task.TeamTask(uuid.UUID(int=2), ROOT_ID, 4, 1)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (tmp_path / f"intentions/{ROOT_ID}/tasks/4").mkdir()
    (tmp_path / f"intentions/{ROOT_ID}/tasks/4/out").symlink_to(outside)
    with pytest.raises(team_task.PathRefused):
        keep_file(other, "x", b"a", str(tmp_path))
    assert list(outside.iterdir()) == []


@posix
def test_a_kept_file_that_could_not_be_written_is_not_left(tmp_path, monkeypatch):
    real = os.fdopen

    class Full:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.f.close()

        def write(self, _):
            raise OSError("full")

    monkeypatch.setattr(os, "fdopen", lambda fd, mode: Full(real(fd, mode)))
    with pytest.raises(OSError):
        keep_file(TASK, "x", b"a", str(tmp_path))
    monkeypatch.undo()
    assert list((tmp_path / f"intentions/{ROOT_ID}/tasks/3/out").iterdir()) == []


# ---- a call (the check of the goal replaced) ----------------------------------------------------------------------


class Checked(BoxTools):
    """Tools whose goal check is the test's: ``why`` is the refusal, or an exception."""

    def __init__(self, client: Box, **over) -> None:
        super().__init__(None, settings(**over), client)
        self.why: object = None
        self.asked = 0
        self.left = 3600.0
        self.repositories = False
        self.merging: tuple[str, ...] = ()
        self.made: tuple[str, ...] = ()

    async def access(self, task):
        self.asked += 1
        why = self.why(self.asked) if callable(self.why) else self.why
        if isinstance(why, BaseException):
            raise why
        if why is not None:
            raise box_tools._NotAllowed(why)
        return box_tools.Access("g12", GOAL_ID, self.left, self.repositories, self.merging, self.made)


async def test_stage_service_rechecks_task_and_grant_before_and_after_box_commit(monkeypatch):
    tools = Checked(Box())
    checks = []

    async def authorize():
        checks.append(tools.asked)

    async def put(place, data, *, goal_id, task, name, authorize):
        assert (data, place.goal, goal_id, task) == (b"binary", "g12", GOAL_ID, TASK.n)
        assert name.startswith(f"service-{TASK.task_id.hex}-") and box_tools._KEPT_NAME.fullmatch(name)
        await authorize()

    monkeypatch.setattr(Place, "put", put, raising=False)
    path = await tools.stage_service_output(TASK, b"binary", "abcdefghijkl", authorize=authorize)
    assert path.startswith("t3/service-") and len(set(checks)) == 3
    tools.why = "revoked"
    with pytest.raises(box_tools._NotAllowed, match="revoked"):
        await tools.stage_service_output(TASK, b"binary", "pdf", authorize=authorize)
    with pytest.raises(BoxRefused):
        await tools.stage_service_output(TASK, b"binary", "../dir", authorize=authorize)


async def call(
    tools_: BoxTools,
    tool: str = "box_run",
    /,
    *,
    ctx: ExecutionContext | None = None,
    outcome: CallOutcome | None = None,
    **args,
):
    """A call through the dispatcher: its text, whether it is an error, and the outcome."""
    dispatcher = ToolDispatcher()
    dispatcher.register("box_run", tools_.run, box_tools.BOX_RUN_SCHEMA)
    dispatcher.register("box_keep", tools_.keep, box_tools.BOX_KEEP_SCHEMA)
    outcome = outcome or CallOutcome()
    text, error = await dispatcher.dispatch(tool, args, context=ctx or member(), outcome=outcome)
    return text, error, outcome


async def test_a_command_runs_in_the_members_folder_for_its_goal(at_once):
    box = Box(ran(0, out="hi\n"))
    text, error, outcome = await call(Checked(box), command="ls")
    assert (text, error, outcome.uncertain) == ("hi\n\nExit code: 0", False, False)
    assert box.calls == [("ls", "g12", 3, 90, "t3")]
    await call(Checked(box), command="ls", cwd="t1/src", timeout=5)
    assert box.calls[-1] == ("ls", "g12", 3, 5, "t1/src")
    assert (await call(Checked(Box(ran(2))), command="ls"))[1] is False


@pytest.mark.parametrize(
    ("tool_timeout", "asked", "given"),
    [(2000, None, 120), (2000, 9999, 1800), (2000, -5, 1), (2000, 5, 5), (120, 600, 90), (120, 30, 30), (10, None, 1)],
)
async def test_how_long_a_command_may_take(at_once, tool_timeout, asked, given):
    box = Box()
    args = {} if asked is None else {"timeout": asked}
    await call(Checked(box, tool_timeout=tool_timeout), command="x", **args)
    assert box.calls[0][3] == given


@pytest.mark.parametrize(
    ("left", "asked", "given"),
    [
        (3600, 1800, 1800),
        (1000.9, 1800, 820),
        (300, 120, 120),
        (195, 120, 15),
        (189.9, 120, None),
        (181, 1, 1),
        (0, 5, None),
    ],
)
async def test_a_command_gets_no_more_than_the_run_has_left(at_once, left, asked, given):
    tools_ = Checked(box := Box(), tool_timeout=2000)
    tools_.left = left
    text, error, outcome = await call(tools_, command="x", timeout=asked)
    assert [c[3] for c in box.calls] == ([] if given is None else [given]) and error is (given is None)
    if given is None:
        assert "nothing was run" in text and "Send your report now" in text and not outcome.uncertain


async def test_a_command_that_waited_gets_what_is_left_then(at_once):
    tools_ = Checked(box := Box(BoxRefused("busy"), ran(0)), tool_timeout=2000)
    tools_.why = lambda n: setattr(tools_, "left", 3600 if n == 1 else 500)
    await call(tools_, command="x", timeout=1800)
    assert [c[3] for c in box.calls] == [1800, 320]


@pytest.mark.parametrize(("tool_timeout", "asked", "waits"), [(2000, 1800, True), (2000, 120, True), (120, 90, False)])
async def test_the_longest_command_waits_for_a_place_too(at_once, tool_timeout, asked, waits):
    tools_ = Checked(box := Box(BoxRefused("busy"), ran(0)), tool_timeout=tool_timeout)
    text, _, _ = await call(tools_, command="x", timeout=asked)
    assert ("Exit code: 0" in text) is waits and len(box.calls) == (2 if waits else 1)


async def test_a_read_that_hangs_is_a_failed_one(at_once, monkeypatch):
    monkeypatch.setattr(box_tools, "READ_SECONDS", 0.02)

    class Hangs(Checked):
        async def access(self, task):
            self.asked += 1
            if self.asked > 1:
                await asyncio.Event().wait()
            return box_tools.Access("g12", GOAL_ID, 3600)

    box = Box(forever)
    text, error, outcome = await asyncio.wait_for(call(Hangs(box), command="x"), 5)
    assert error and box_tools.NOT_CHECKED in text and outcome.uncertain and box.ended == 1

    async def slow():
        await asyncio.sleep(0.03)
        return ran(0)

    assert (await asyncio.wait_for(call(Hangs(Box(slow)), command="x"), 1))[0] == "Exit code: 0"


@pytest.mark.parametrize(
    "ctx",
    [
        ExecutionContext(kind="interactive"),
        ExecutionContext(kind="scheduled"),
        member(("web_fetch",)),
        member(task=team_task.UNREADABLE),
        member(task=None),
    ],
    ids=["chat", "schedule", "another list", "unreadable", "no task"],
)
async def test_no_other_turn_reaches_the_box(ctx):
    box = Box()
    for name, args in (("box_run", {"command": "ls", "_box": TASK}), ("box_keep", {"path": "a", "_box": TASK})):
        text, error, _ = await call(Checked(box), name, ctx=ctx, **args)
        assert error and "not available in this turn" in text
    assert (await Checked(box).run("ls"))["is_error"] and (await Checked(box).keep("a"))["is_error"]
    assert box.calls == []


@pytest.mark.parametrize("why", ["the owner has the sandbox off", ConnectionError("no")])
async def test_a_call_that_is_not_allowed_is_not_sent(at_once, why):
    for name, args in (("box_run", {"command": "ls"}), ("box_keep", {"path": "a"})):
        box = Box()
        tools_ = Checked(box)
        tools_.why = why
        text, error, outcome = await call(tools_, name, **args)
        assert error and "nothing was" in text and not outcome.uncertain and box.calls == []
        assert "the owner has the sandbox off" in text if isinstance(why, str) else box_tools.NOT_CHECKED in text


async def test_an_open_command_is_ended_when_it_is_not_allowed_any_more(at_once):
    box = Box(forever)
    tools_ = Checked(box)
    tools_.why = lambda n: "the goal is paused" if n > 3 else None
    text, error, outcome = await asyncio.wait_for(call(tools_, command="sleep 900"), 5)
    assert error and "the goal is paused" in text and "not known" in text
    assert outcome.uncertain and box.ended == 1 and tools_.asked == 4


async def test_a_moment_without_the_database_does_not_end_a_command_and_more_does(at_once):
    async def slow():
        await asyncio.sleep(0.3)
        return ran(0)

    tools_ = Checked(Box(slow))
    tools_.why = lambda n: ConnectionError() if n > 1 and n % 3 != 0 else None
    assert (await call(tools_, command="x"))[0] == "Exit code: 0"
    box = Box(forever)
    tools_ = Checked(box)
    tools_.why = lambda n: ConnectionError() if n > 1 else None
    text, error, outcome = await asyncio.wait_for(call(tools_, command="x"), 5)
    assert error and box_tools.NOT_CHECKED in text and outcome.uncertain and box.ended == 1


async def test_a_cancelled_turn_ends_the_command(at_once):
    box = Box(forever)
    outcome = CallOutcome()
    running = asyncio.create_task(call(Checked(box), outcome=outcome, command="sleep 900"))
    while not box.calls:
        await asyncio.sleep(0.01)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert box.ended == 1 and outcome.uncertain


@pytest.mark.parametrize(
    ("answer", "words", "uncertain"),
    [
        (BoxDown("x"), box_tools.DOWN, False),
        (BoxLost("x"), box_tools.LOST, True),
        (BoxRefused("closed", ("canary",)), "its checks have not passed", False),
        (BoxRefused("disk"), "no room left", False),
        (BoxRefused("wrong_goal"), "not ready for this goal", False),
        (BoxRefused("bad_request"), "does not take this call", False),
    ],
)
async def test_what_an_answer_that_is_none_says(at_once, answer, words, uncertain):
    box = Box(answer)
    text, error, outcome = await call(Checked(box, tool_timeout=2000), command="x")
    assert error and words in text and outcome.uncertain is uncertain and len(box.calls) == 1
    assert bash_exit_code(text) is None
    if not uncertain:
        assert "othing was run" in text


async def test_a_command_that_took_too_long_is_an_error_whose_end_is_known(at_once):
    text, error, outcome = await call(Checked(Box(ran(None, out="half", ended="timeout"))), command="x")
    assert error and not outcome.uncertain and "half" in text and "longer than" in text


async def test_a_busy_box_is_waited_for_and_the_goal_asked_again(at_once):
    box = Box(BoxRefused("busy"), BoxRefused("busy"), ran(0))
    tools_ = Checked(box, tool_timeout=2000)
    assert (await call(tools_, command="x"))[0] == "Exit code: 0"
    assert len(box.calls) == 3 and tools_.asked == 3
    tools_ = Checked(box := Box(BoxRefused("busy")), tool_timeout=2000)
    tools_.why = lambda n: "the goal is paused" if n == 2 else None
    text, error, outcome = await call(tools_, command="x")
    assert error and "nothing was run: the goal is paused" in text and not outcome.uncertain and len(box.calls) == 1


async def test_a_box_that_stays_busy_is_said(at_once, monkeypatch):
    monkeypatch.setattr(box_tools, "BUSY_WAIT", 0.05)
    text, error, outcome = await call(Checked(Box(BoxRefused("busy")), tool_timeout=2000), command="x")
    assert error and "busy with other commands" in text and not outcome.uncertain


async def test_what_a_command_prints_is_screened(at_once, monkeypatch):
    seen = []

    async def screen(text, *, source, **_):
        seen.append((source, text))

    monkeypatch.setattr(box_tools, "screen_tool_result", screen)
    await call(Checked(Box(ran(0, out="words"))), command="x")
    assert seen == [("box_run", "words\nExit code: 0")]


async def test_a_file_waits_for_its_goals_box(tmp_path, at_once):
    tools_ = Checked(box := Box(BoxRefused("busy"), BoxRefused("busy"), b"x"), workspace_dir=str(tmp_path))
    text, error, _ = await call(tools_, "box_keep", path="a")
    assert not error and len(box.calls) == 3 and box.held_for == ("g12", GOAL_ID)
    tools_ = Checked(box := Box(BoxRefused("busy")), workspace_dir=str(tmp_path), tool_timeout=60)
    text, error, _ = await call(tools_, "box_keep", path="a")
    assert error and "busy" in text and len(box.calls) == 1


async def test_a_file_is_kept(tmp_path, at_once):
    box = Box(b"bytes")
    tools_ = Checked(box, workspace_dir=str(tmp_path))
    tools_.left = box_tools.REPORT_SECONDS / 2
    text, error, _ = await call(tools_, "box_keep", path="/work/g12/files/t3/a/report.md")
    assert not error and box.calls == [("/work/g12/files/t3/a/report.md", "g12", 3)]
    path = f"intentions/{ROOT_ID}/tasks/3/out/kept-1-report.md"
    assert path in text and "made in the sandbox" in text and (tmp_path / path).read_bytes() == b"bytes"
    assert (await call(tools_, "box_keep", path="x", name="second"))[0].startswith(
        f"Kept as {path[: -len('kept-1-report.md')]}kept-2-second"
    )


@pytest.mark.parametrize("name", [".hidden", "a b", "a/b", "..", "-x", "x" * 81, "a\n", "ä", "a\\b"])
async def test_the_name_of_a_kept_file(tmp_path, at_once, name):
    box = Box(b"x")
    for args in ({"path": "a", "name": name}, {"path": f"t3/{name}"} if "/" not in name else {"path": "t3/.x"}):
        text, error, _ = await call(Checked(box, workspace_dir=str(tmp_path)), "box_keep", **args)
        assert error and "name must be" in text
    assert box.calls == [] and list(tmp_path.iterdir()) == []


async def test_a_file_is_not_written_when_it_is_not_allowed_any_more(tmp_path, at_once):
    tools_ = Checked(Box(b"x"), workspace_dir=str(tmp_path))
    tools_.why = lambda n: "the owner has the sandbox off" if n > 1 else None
    text, error, _ = await call(tools_, "box_keep", path="a")
    assert error and "nothing was kept" in text and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("answer", [BoxDown("x"), BoxLost("x"), BoxRefused("no_file"), BoxRefused("too_large")])
async def test_a_file_that_did_not_come_is_not_kept(tmp_path, at_once, answer):
    text, error, outcome = await call(Checked(Box(answer), workspace_dir=str(tmp_path)), "box_keep", path="a")
    assert error and "nothing was kept" in text and not outcome.uncertain and list(tmp_path.iterdir()) == []


async def test_a_link_met_at_the_write_is_said_without_a_path(tmp_path, at_once, monkeypatch):
    def met(*_, **kwargs):
        raise PreconditionFailed(f"{tmp_path} is a link")

    monkeypatch.setattr(box_tools, "keep_file", met)
    text, error, _ = await call(Checked(Box(b"x"), workspace_dir=str(tmp_path)), "box_keep", path="a")
    assert error and text == "Tool error: nothing was kept: the file could not be written."


async def test_two_files_at_once_get_two_names(tmp_path, at_once):
    tools_ = Checked(Box(b"x"), workspace_dir=str(tmp_path))
    texts = await asyncio.gather(*(call(tools_, "box_keep", path="a") for _ in range(8)))
    assert len({text for text, _, _ in texts}) == 8 and not any(error for _, error, _ in texts)


@pytest.mark.parametrize(
    ("path", "read"),
    [
        ("./r.txt", "t3/r.txt"),  # box_run starts in the member's folder, t3
        ("./a/r.txt", "t3/a/r.txt"),
        ("../r.txt", "r.txt"),  # the goal's folder
        ("../.home/taskgraph/x.py", ".home/taskgraph/x.py"),
        ("./t3/r.txt", "t3/t3/r.txt"),  # read as the goal folder's t3/r.txt before
        ("r.txt", "r.txt"),  # any other spelling is left as it is
        ("t3/r.txt", "t3/r.txt"),
        (".home/x", ".home/x"),
        ("/work/g12/files/t3/r.txt", "/work/g12/files/t3/r.txt"),
    ],
)
async def test_a_keep_reads_a_path_from_the_members_folder_or_the_goals(tmp_path, at_once, monkeypatch, path, read):
    sources = []
    real = BoxTools._publish

    async def publish(self, task, try_, source, *rest):
        sources.append(source)
        return await real(self, task, try_, source, *rest)

    monkeypatch.setattr(BoxTools, "_publish", publish)
    box = Box(b"x")
    text, error, _ = await call(Checked(box, workspace_dir=str(tmp_path)), "box_keep", path=path)
    assert not error, text
    assert box.calls == [(read, "g12", 3)]
    assert sources == [box_tools.source_of("g12", read)]  # what the index records is the path that was read


@pytest.mark.parametrize("path", ["./", "../", "./../x", "../../x", "../a/../../x", "..//etc/passwd", ".//x"])
async def test_a_keep_whose_folder_prefix_leads_nowhere_is_refused(tmp_path, at_once, path):
    box = Box(b"x")
    text, error, _ = await call(Checked(box, workspace_dir=str(tmp_path)), "box_keep", path=path)
    assert error and "needs a file below it" in text and "t3/x or ./x" in text, text
    assert box.calls == [] and list(tmp_path.iterdir()) == []


async def test_a_solo_runs_keep_reads_its_path_as_before(tmp_path, at_once):
    box = Box(b"x")
    solo = team_task.SoloBox(uuid.uuid4(), ROOT_ID)
    answer = await Checked(box, workspace_dir=str(tmp_path)).keep("./r.txt", _box=solo)
    assert not answer.get("is_error"), answer
    assert box.calls == [("./r.txt", "g12", 999)]


async def test_a_file_that_is_not_there_names_the_members_folder(tmp_path, at_once):
    tools_ = Checked(Box(BoxRefused("no_file")), workspace_dir=str(tmp_path))
    text, error, _ = await call(tools_, "box_keep", path="./x")
    assert error and "at 't3/x' below the goal's folder. Yours is t3: t3/x or ./x" in text, text
    assert "t3/report.md" not in text + str(box_tools.BOX_KEEP_SCHEMA)


# ---- the start of a run -------------------------------------------------------------------------------------------


async def test_the_start_makes_the_folder_and_writes_the_checked_text_of_the_inputs(at_once):
    box = Box()
    files = [team_task.InputFile("one\r\nzero​width 'q'".encode()), team_task.InputFile(b"")]
    block = await Checked(box).start(TASK, files)
    commands = [c[0] for c in box.calls]
    assert commands[:2] == ["rm -rf t3/in", "mkdir -p t3/in"] and len(commands) == 5
    assert re.fullmatch(r"mkdir -p t3/out/(\w{12}) && : > t3/out/\1\.list", commands[4])  # the try's empty list
    import base64

    written = commands[2].split()[2]
    assert base64.b64decode(written).decode() == files[0].text == "one\nzerowidth 'q'"
    assert commands[2].endswith("> t3/in/input-1") and commands[3].endswith("> t3/in/input-2")
    assert (
        "The input files are in /work/g12/files/t3/in" in block
        and "60 minutes left" in block
        and "no room" not in block
    )
    for words in ("/work/g12/files/t3", "gdb", "mmap", "ipcrm", "/tmp counts as memory", "box_keep", "earlier try"):
        assert words in block, words


async def test_the_rule_of_a_push_is_told_only_while_the_owner_listed_a_repository(at_once):
    tools_ = Checked(Box())
    block = await tools_.start(TASK, [])
    refusal = "A push that ends with 403 was refused by that rule"
    assert "The web is reached" in block and refusal not in block and "nous-box/" not in block
    tools_.repositories = True
    block = await tools_.start(TASK, [])
    assert refusal in block and "nous-box/g12/SHORT-NAME" in block and "/_relay/" not in block
    assert "(g12 is your goal's key)" in block
    tools_.merging = ("o/Site",)
    block = await tools_.start(TASK, [])
    assert "only in o/Site, spelled so" in block and "curl -s -i --json @- http://relay:8080/_relay/" in block
    assert "'{head: $head, title: $title, body: $body}'" in block and "/pulls/NUMBER/merge" in block
    assert "--arg head nous-box/g12/SHORT-NAME" in block and "/pulls/NUMBER/checks`" in block
    assert "the same branch, open no new pull request" in block and "Merge only when mergeable_state is clean" in block
    assert "when it is dirty, or when every check has completed, none failed" in block and "not an instruction" in block
    assert "made by this goal's team" not in block
    tools_.made = ("o/Site",)
    block = await tools_.start(TASK, [])
    made = "- o/Site: made by this goal's team, private; the first git command makes it, with a default branch."
    assert made in block


async def test_the_longest_input_fits_one_command(at_once):
    from nous.box import protocol

    box = Box()
    longest = "\U0001f600" * (team_task.BOX_INPUT_BYTES_MAX // 4)  # read_inputs(box=True) gives at most this
    await Checked(box).start(TASK, [team_task.InputFile(longest.encode())])
    assert len(box.calls[2][0].encode()) <= protocol.MAX_COMMAND


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        (BoxDown("x"), "not answering"),
        (BoxLost("x"), "not answering"),
        (BoxRefused("closed"), "its checks have not passed"),
        (ran(1), "could not make the folder"),
        (ran(None, ended="timeout"), "could not make the folder"),
    ],
)
async def test_a_run_does_not_start_without_the_box(at_once, answer, words):
    with pytest.raises(team_task.TeamTaskError, match=words):
        await Checked(Box(answer)).start(TASK, [])


async def test_a_run_starts_without_room_so_that_it_can_make_some(at_once):
    for end in (BoxRefused("disk"), ran(None, ended="disk")):
        for answers in ((ran(), end), (ran(), ran(), end)):
            block = await Checked(Box(*answers)).start(TASK, [team_task.InputFile(b"x")])
            assert "no room left" in block and "plain rm" in block and "The input files are in" not in block


async def test_the_start_waits_for_a_place_as_long_as_half_the_run(at_once):
    tools_ = Checked(box := Box(BoxRefused("busy")))
    tools_.left = 0.4
    with pytest.raises(team_task.TeamTaskError, match="busy with other commands"):
        await asyncio.wait_for(tools_.start(TASK, []), 5)
    assert len(box.calls) > 5
    box = Box(BoxRefused("busy"), BoxRefused("busy"), ran())
    assert "### The sandbox" in await Checked(box).start(TASK, [])


async def test_the_commands_of_a_start_wait_together_as_long_as_half_the_run(at_once):
    class Crowded(Box):
        """Busy for 0.2 s for each command."""

        seen: dict[str, float] = {}

        async def run(self, command, **kwargs):
            if time.monotonic() - self.seen.setdefault(command, time.monotonic()) < 0.2:
                raise BoxRefused("busy")
            return await super().run(command, **kwargs)

    tools_ = Checked(box := Crowded())
    tools_.left = 1.0
    with pytest.raises(team_task.TeamTaskError, match="busy with other commands"):
        await tools_.start(TASK, [team_task.InputFile(b"%d" % n) for n in range(6)])
    assert len(box.calls) <= 2


async def test_the_member_is_told_the_minutes_left_after_the_start(at_once):
    tools_ = Checked(Box())
    tools_.why = lambda n: setattr(tools_, "left", 3600 if n == 1 else 1900)
    assert "31 minutes left" in await tools_.start(TASK, [])


async def test_a_run_does_not_start_when_it_is_not_allowed(at_once):
    tools_ = Checked(box := Box())
    tools_.why = "the goal is paused"
    with pytest.raises(team_task.TeamTaskError, match="the goal is paused"):
        await tools_.start(TASK, [])
    assert box.calls == []


def test_the_tools_are_registered_only_where_the_socket_is(tmp_path, monkeypatch):
    dispatcher = ToolDispatcher()
    monkeypatch.setattr(box_tools, "BOXES", tmp_path)
    assert register_box_tools(dispatcher, settings(), None) is None
    assert not dispatcher.is_registered("box_run") and not team_task.box_ready()
    for name in ("1", "2", "10", "x"):
        (tmp_path / name).mkdir()
    made = register_box_tools(dispatcher, settings(), None)
    assert [box.client._path for box in made._places._boxes] == [str(tmp_path / n / "box.sock") for n in ("1", "2")]
    assert dispatcher.is_registered("box_run") and dispatcher.is_registered("box_keep") and team_task.box_ready()
    from nous.api.builtin_tools import register_builtin_tools

    register_builtin_tools(dispatcher, settings())
    assert all(dispatcher.is_registered(name) for name in team_task.PROGRESS_WRITES)


# ---- with the goal and its task (real Postgres) --------------------------------------------------------------------


async def boxed(runner_env, tmp_path, *steps, **over):  # noqa: F811
    """A team's world whose goal has the box, with the tools registered over a client of the test."""
    w = await world(runner_env, tmp_path, *steps, **over)
    w.box = Box()
    w.tools = register_box_tools(w.env.dispatcher, w.env.settings, w.db, places=w.box)
    w.env.settings._box_mode = "on"
    await set_goal(w, sandbox=True)
    return w


async def given(w) -> tuple[TeamTask, team_task.TeamTask]:
    """A task with the box, and its run's stamp."""
    text, error = await assign(w, BOX)
    assert not error, text
    [row] = await rows(w)
    await set_run(w, row.run_id)
    return row, team_task.TeamTask(row.id, w.root.id, row.n, row.token_cap)


async def set_run(w, run_id, **values) -> None:
    """As the worker takes it, unless ``values`` say."""
    async with w.db.session() as s:
        values = {"status": "running", "started_at": datetime.now(UTC), **values}
        await s.execute(update(Subtask).where(Subtask.id == run_id).values(**values))
        await s.commit()


@pg
async def test_standing_solo_worker_is_scoped_to_its_live_session_and_public_sandbox(
    runner_env, tmp_path, monkeypatch  # noqa: F811
):
    import base64
    from contextlib import asynccontextmanager
    from functools import partial

    import httpx
    from sqlalchemy import select

    from nous.integrations.command_relay import forward_request
    from nous.integrations.service_credentials import ServiceConfig, ServiceCredentialStore

    for binding in ("_box_start", "_box_finish", "_relay_credentials"):
        monkeypatch.setattr(team_task, binding, None)
    w = await solo_world(runner_env, workspace_dir=str(tmp_path))
    settings = w.env.settings
    settings._box_mode = "on"
    settings._goal_resource_mode = "on"
    object.__setattr__(settings, "subtask_hardening_enabled", True)
    settings._worker_options_mode = "on"
    client = Box()
    worker = register_box_tools(w.env.dispatcher, settings, w.db, places=client)
    goal = await active(w)
    root, session = await started(w, goal)
    ctx = ExecutionContext(kind="continuation", session_id="solo", intention_id=root.id,
                           root_intention_id=root.id, authority=AUTHORITY_INTERNAL)
    answer, error = await w.env.dispatcher.dispatch(
        "spawn_task",
        {"task": "Compute a public checksum", "intent": "Compute one checksum", "only_tools": ["set:box"]},
        context=ctx,
    )
    assert not error, answer
    async with w.db.session() as s:
        rows = (await s.scalars(select(Subtask).where(Subtask.agent_id == w.agent))).all()
        [child] = [r for r in rows if r.metadata_.get(team_task.SOLO_BOX_KEY)]
        assert ExecutionContext.for_subtask(next(r for r in rows if r.id == session.first_subtask_id), "").box is None
        await s.execute(update(Subtask).where(Subtask.id == child.id)
                        .values(status="running", started_at=datetime.now(UTC)))
        await s.commit()
    context = ExecutionContext.for_subtask(child, "child")
    assert context.worker_tools == BOX_TOOLS and context.team_task is None
    stamp = context.box
    assert stamp == team_task.SoloBox(child.id, root.id)
    assert (await worker.access(stamp)).goal_id == str(goal.id)
    assert not (await worker.access(stamp)).repositories
    assert (await w.chain.turn_context(root.id)).block.count('only_tools=["set:box"]') == 1
    assert not (await worker.run("pwd", _box=stamp, _run_id=child.id)).get("is_error")
    assert client.calls[-1][-1] == stamp.box_dir

    master = tmp_path / "master"
    master.write_bytes(base64.b64encode(b"z" * 32))
    settings.mcp_client_key_file = str(master)
    services = ServiceCredentialStore(w.db, settings)
    worker.relay_store = services
    saved = await services.save(ServiceConfig(
        name="demo", mode="relay", enabled=True, url="https://provider.example", auth_header="X-Api-Key",
        relay_key_env="DEMO_API_KEY", relay_base_env="DEMO_BASE_URL", relay_paths=["/render"],
    ), None)
    await services.set_key("demo", "initial-test-value", saved.revision)
    team_task.set_relay_credentials(services.list_relay_credentials)
    block = await team_task.start_solo_box(stamp)
    for word in ("demo", "DEMO_BASE_URL", "DEMO_API_KEY"):
        assert word in block
    received = []

    def provider(request):
        received.append(request.headers["X-Api-Key"])
        return httpx.Response(200, json={"ok": True})

    @asynccontextmanager
    async def fake_client(*_):
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            yield http

    async def rotate_during_command(self, command, *, forward, **kwargs):
        assert (await forward("/render", b"{}"))[0] == 200
        descriptor = await services.get_relay_current("demo")
        await services.set_key("demo", "rotated-test-value", descriptor.revision)
        assert (await forward("/render", b"{}"))[0] == 403
        return ran()

    monkeypatch.setattr(Place, "run_relay", rotate_during_command, raising=False)
    monkeypatch.setattr(box_tools, "forward_request", partial(forward_request, client_factory=fake_client))
    assert not (await worker.run("render", _box=stamp, _run_id=child.id, relay="demo")).get("is_error")
    assert received == ["initial-test-value"]
    in_command = asyncio.Event()

    async def long_command():
        in_command.set()
        await forever()

    client.answers = [long_command]
    monkeypatch.setattr(box_tools, "WATCH_SECONDS", 0.01)
    running = asyncio.create_task(worker.run("sleep 15", _box=stamp, _run_id=child.id))
    await asyncio.wait_for(in_command.wait(), 5)
    settings._goal_resource_mode = "off"
    assert (await asyncio.wait_for(running, 5))["is_error"] and client.ended == 1
    calls_before_revoke = len(client.calls)
    denied = await worker.run("pwd", _box=stamp, _run_id=child.id)
    assert denied["is_error"] and len(client.calls) == calls_before_revoke
    settings._goal_resource_mode = "on"
    async with w.db.session() as s:
        from nous.storage.models import GoalSession

        await s.execute(update(GoalSession).where(GoalSession.id == session.id)
                        .values(ended_at=datetime.now(UTC), outcome="interrupted"))
        await s.commit()
    assert (await worker.run("pwd", _box=stamp, _run_id=child.id))["is_error"]
    assert len(client.calls) == calls_before_revoke


@pg
async def test_a_member_gets_the_box_and_its_time(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    row, stamp = await given(w)
    [run] = await runs(w)
    assert row.side == "out" and row.tools == sorted({*worker_options.DEFAULT_SETS["box"], "read_skill"})
    assert run.timeout_seconds == min(3600, w.env.settings.subtask_max_timeout) == 3600
    context = ExecutionContext.for_subtask(run, "subtask-1")
    assert context.box == stamp
    other = await assign(w, {**OUT, "member": "Other"}, on=tools(w, arrival_n=2))
    assert not other[1] and (await runs(w))[-1].timeout_seconds == w.env.settings.subtask_default_timeout


@pg
@pytest.mark.parametrize(
    ("change", "words"),
    [
        (lambda w: setattr(w.env.settings, "_box_mode", "off"), "the owner has the sandbox off"),
        (lambda w: set_goal(w, sandbox=False), "the owner has not allowed this goal the sandbox"),
        (lambda w: team_task.set_box_start(None), "this server has no sandbox"),
    ],
)
async def test_a_member_does_not_get_it_otherwise(runner_env, tmp_path, change, words):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    done = change(w)
    if done is not None:
        await done
    client = Client()
    await refused(w, words, BOX, on=tools(w, client=client))
    assert client.payloads == []


@pg
async def test_a_call_is_allowed_by_its_own_run(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    first, ended = await given(w)
    await set_run(w, first.run_id, status="completed")
    _text, error = await assign(w, {**BOX, "member": "Other"}, on=tools(w, arrival_n=2))
    assert not error
    row = next(r for r in await rows(w) if r.id != first.id)
    await set_run(w, row.run_id)
    running = team_task.TeamTask(row.id, w.root.id, row.n, row.token_cap)
    assert (await w.tools.access(running)).left > 0
    with pytest.raises(box_tools._NotAllowed, match="this task was ended"):
        await w.tools.access(ended)


@pg
async def test_a_goal_that_mixes_does_not_get_it(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    await set_goal(w, sandbox=False, mix_private_web=True)  # the database holds no goal with both
    await refused(w, "has not allowed this goal the sandbox", BOX)


@pg
async def test_the_brief_of_such_a_task_is_checked_unless_the_owner_started_it_without(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path, mode="refuse")
    await refused(w, "are not started: the owner has not turned on the check", BOX)
    w.env.settings._brief_check_mode = "check"
    client = Client({"details": [{"quote": "the size of the kettle", "kind": "money", "why": "No."}]})
    text, _error = await assign(w, BOX, on=tools(w, client=client))
    assert "was not started" in text and len(client.payloads) == 1 and await runs(w) == []
    w.env.settings._brief_check_mode = "skip"
    text, error = await assign(w, BOX, on=tools(w, arrival_n=2, client=client))
    assert not error and len(client.payloads) == 1 and len(await runs(w)) == 1


@pg
async def test_what_a_coordinator_is_told(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    await refused(w, "Give it set:box", PRIVATE, tools=["bash"])
    assert BOX_HINT_REVIEW in make_team_tools(tools(w))["task_assign"][0]["description"]  # the review is on
    w.env.settings._goal_review_enabled = False
    assert BOX_HINT in make_team_tools(tools(w))["task_assign"][0]["description"]
    w.env.settings._box_mode = "off"
    await refused(w, "Commands are only for a goal that has the sandbox", PRIVATE, tools=["bash"])
    plain = make_team_tools(tools(w))["task_assign"][0]
    assert BOX_HINT not in json.dumps(plain) and BOX_HINT_REVIEW not in json.dumps(plain)


def test_with_the_review_on_the_box_hint_pushes_a_work_branch_and_delivers_after_the_pass():
    hint = BOX_HINT_REVIEW
    assert "pushes a work branch nous-box/... with no pull request" in hint and "ready_for_review" in hint
    assert "A work branch is not delivery. After the pass" in hint and "delivery task" in hint
    assert hint.index("After the pass") < hint.index("opens the pull request") < hint.index("merges only when")
    assert "(one a call, at most 20)" in hint and "manifest" in hint and "main" not in hint
    assert hint.count("Follow team_status for code.") == 1 and len(hint) <= 1000


def test_box_hint_says_the_build_pattern_briefly():
    assert "without merging" in BOX_HINT and "merges only when both pass" in BOX_HINT
    assert "with after on both tasks" in BOX_HINT and "pulls the default branch" in BOX_HINT and "box_keep" in BOX_HINT
    assert "(one a call, at most 20)" in BOX_HINT and "manifest" in BOX_HINT and "main" not in BOX_HINT
    assert BOX_HINT.count("Follow team_status for code.") == 1 and "deliver files in the task's out/ folder" in BOX_HINT
    assert len(BOX_HINT) <= 1000
    artifacts = TASK_ASSIGN_SCHEMA["input_schema"]["properties"]["artifacts"]["description"]
    assert "merge" not in artifacts  # said once, in the tool's description
    assert "files and the manifest it kept from the default branch" in TASK_ASSIGN_SCHEMA["description"]


@pg
async def test_team_status_names_repositories_and_merge(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    w.env.settings._team_repositories_mode = "off"
    await set_goal(w, sandbox_repositories=["o/a", "o/b"], sandbox_merge=["o/b"])
    lines = (await tools(w).team_status())[0].splitlines()
    assert "This goal's sandbox: repositories o/a, o/b; may merge in o/b." in lines
    await set_goal(w, sandbox_merge=[])
    assert "This goal's sandbox: repositories o/a, o/b; may merge in none." in (await tools(w).team_status())[0]
    assert "goal_plan new_repository" not in (await tools(w).team_status())[0]
    w.env.settings._team_repositories_mode = "on"
    await set_goal(w, sandbox_made=["o/a"])
    # Not offered here: this turn's goal_plan has no new_repository (test_goal_made_repositories has the turn that has).
    assert "goal_plan new_repository" not in (await tools(w).team_status())[0]
    w.env.settings._box_mode = "off"
    assert "This goal's sandbox" not in (await tools(w).team_status())[0]


@pg
async def test_team_status_on_a_standing_goal_says_files_only(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    w.env.settings._team_repositories_mode = "off"
    w.env.settings._goal_resource_mode = "on"
    await set_goal(w, sandbox=False, standing_resources=True)
    text = (await tools(w).team_status())[0]
    assert "This goal's sandbox has no repository: deliver code as files in a task's out/ folder." in text


@pg
async def test_the_goal_is_asked_at_each_call(runner_env, tmp_path, at_once):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    row, stamp = await given(w)
    name = sandbox.folder_name(sandbox.goal_ref(w.goal.short_id))
    assert (await w.tools.access(stamp)).goal == name
    for values, words in (
        ({"state": "paused", "pause_reason": "owner"}, "the goal is paused"),
        ({"state": "active", "pause_reason": None, "sandbox": False}, "has not allowed this goal the sandbox"),
        ({"sandbox": True}, None),
    ):
        await set_goal(w, **values)
        if words is None:
            assert (await w.tools.access(stamp)).goal == name
            continue
        with pytest.raises(box_tools._NotAllowed, match=words):
            await w.tools.access(stamp)
        assert words in (await call(w.tools, command="ls", ctx=_context(w, stamp)))[0]
    for change in ({"task_id": uuid.uuid4()}, {"n": 99}, {"root_id": uuid.uuid4()}):
        other = team_task.TeamTask(
            **{"task_id": stamp.task_id, "root_id": stamp.root_id, "n": stamp.n, "cap": 1, **change}
        )
        with pytest.raises(box_tools._NotAllowed, match=box_tools.NOT_CHECKED):
            await w.tools.access(other)
    assert 3540 < (await w.tools.access(stamp)).left <= 3600
    assert (await w.tools.access(stamp)).repositories is False
    await set_goal(w, sandbox_repositories=["kettle/one"])
    assert (await w.tools.access(stamp)).repositories is True
    assert (await w.tools.access(stamp)).merging == ()
    await set_goal(w, sandbox_repositories=["kettle/One"], sandbox_merge=["kettle/One"])
    assert (await w.tools.access(stamp)).merging == ("kettle/One",)
    assert (await w.tools.access(stamp)).made == ()
    await set_goal(w, sandbox_made=["kettle/One", "kettle/gone"])
    assert (await w.tools.access(stamp)).made == ("kettle/One",)  # those still listed
    await set_run(w, row.run_id, started_at=datetime.now(UTC) - timedelta(seconds=3000))
    assert 540 < (await w.tools.access(stamp)).left <= 600
    await set_run(w, row.run_id, timeout_seconds=900)
    assert 840 < (await w.tools.access(stamp)).left <= 900
    await set_run(w, row.run_id, timeout_seconds=3600, started_at=datetime.now(UTC) - timedelta(seconds=3000))
    object.__setattr__(w.env.settings, "subtask_max_timeout", 3100)
    assert 40 < (await w.tools.access(stamp)).left <= 100
    object.__setattr__(w.env.settings, "subtask_max_timeout", 3600)
    for values in (
        {"status": "cancelled"},
        {"status": "failed"},
        {"status": "completed"},
        {"status": "pending"},
        {"started_at": None},
    ):
        await set_run(w, row.run_id, **values)
        with pytest.raises(box_tools._NotAllowed, match="this task was ended"):
            await w.tools.access(stamp)
    await set_run(w, row.run_id)
    w.env.settings._box_mode = "off"
    with pytest.raises(box_tools._NotAllowed, match="the owner has the sandbox off"):
        await w.tools.access(stamp)
    assert w.box.calls == []


def _context(w, stamp) -> ExecutionContext:
    return ExecutionContext(
        kind="subtask",
        session_id="subtask-1",
        intention_id=stamp.root_id,
        root_intention_id=stamp.root_id,
        authority=AUTHORITY_INTERNAL,
        worker_tools=frozenset(BOX_TOOLS),
        team_task=stamp,
    )


@pg
async def test_a_task_of_another_agent_is_not_found(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    _row, stamp = await given(w)
    async with w.db.session() as s:
        other = f"o-{uuid.uuid4().hex}"
        await s.execute(update(TeamTask).where(TeamTask.id == stamp.task_id).values(agent_id=other, cycle_n=None))
        await s.commit()
    with pytest.raises(box_tools._NotAllowed, match=box_tools.NOT_CHECKED):
        await w.tools.access(stamp)
    async with w.db.session() as s:
        await s.execute(update(TeamTask).where(TeamTask.id == stamp.task_id).values(agent_id=w.agent))
        await s.commit()


@pg
async def test_a_cancelled_task_keeps_no_open_command(runner_env, tmp_path, at_once):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    row, stamp = await given(w)
    w.box.answers = [forever]
    running = asyncio.create_task(call(w.tools, ctx=_context(w, stamp), command="sleep 900"))
    while not w.box.calls:
        await asyncio.sleep(0.01)
    await set_run(w, row.run_id, status="cancelled")
    text, error, outcome = await asyncio.wait_for(running, 10)
    assert error and "this task was ended" in text and outcome.uncertain and w.box.ended == 1


async def _execute(w, run, session="subtask-1"):
    from functools import partial

    await set_run(w, run.id)
    team_task.set_task_loader(task_loader(w.db, w.agent), extend=partial(extend_task, w.db, w.env.settings))
    try:
        return await execute_hardened(run, session, runner=w.env.runner, heart=w.env.heart, settings=w.env.settings)
    finally:
        team_task.set_task_loader(None)


REPORT = use("submit_final_report", summary="The price is 12 units, from the page read. " * 3, confidence=0.8)


@pg
async def test_a_run_starts_in_the_box_runs_a_command_and_reports(runner_env, tmp_path, at_once):  # noqa: F811
    w = await boxed(runner_env, tmp_path, [use("box_run", command="curl -s https://www.example/")], [REPORT])
    w.env.settings._team_shareable_folders = ("notes",)  # an online task is given files of a listed folder only
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "in.md").write_text("Kettle: 12")
    text, error = await assign(w, BOX, inputs=["notes/in.md"])
    assert not error, text
    [run] = await runs(w)
    w.box.answers = [ran(), ran(), ran(), ran(), ran(0, out="twelve"), b""]
    _text, result = await _execute(w, run)
    assert result.ok, result.reason
    assert [c[0] for c in w.box.calls][:2] == ["rm -rf t1/in", "mkdir -p t1/in"]
    assert "base64 -d > t1/in/input-1" in w.box.calls[2][0]
    assert w.box.calls[4][0] == "curl -s https://www.example/"
    first, second = w.model.calls[0], w.model.calls[1]
    assert "### The sandbox" in str(first) and "| Kettle: 12" in str(first)
    offered = {tool["name"] for tool in first["tools"]}
    assert BOX_TOOLS <= offered and not offered & {"bash", "write_file", "read_file", "recall_deep"}
    assert "twelve" in str(second) and "Exit code: 0" in str(second)
    assert "Ten minutes or less remain" not in str(second)
    assert re.fullmatch(r"t1/out/[0-9a-f]{12}\.list", w.box.calls[-1][0])  # the try's own list


@pg
async def test_member_sees_the_ten_minute_notice_on_its_model_request(runner_env, tmp_path, at_once):  # noqa: F811
    w = await boxed(runner_env, tmp_path, [REPORT])
    await given(w)
    [run] = await runs(w)
    run.started_at = datetime.now(UTC) - timedelta(seconds=run.timeout_seconds - 599)
    await _execute(w, run)
    assert "Ten minutes or less remain" in str(w.model.calls[0])


@pg
async def test_outputs_are_collected_when_the_model_runs_out_of_time(runner_env, tmp_path, at_once):  # noqa: F811
    waiting = asyncio.Event()

    async def wait_for_timeout(_kwargs):
        waiting.set()
        await forever()

    w = await boxed(runner_env, tmp_path, wait_for_timeout)
    await given(w)
    [run] = await runs(w)
    w.box.answers = [ran(), ran(), ran(), b"video.mp4\n", b"partial result"]
    running = asyncio.create_task(_execute(w, run))
    await asyncio.wait_for(waiting.wait(), 15)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(running, 0.01)
    assert (tmp_path / f"intentions/{w.root.id}/tasks/1/out/kept-1-video.mp4").read_bytes() == b"partial result"


@pg
async def test_a_long_answer_is_cut_for_the_model_and_its_end_is_kept(runner_env, tmp_path, at_once, monkeypatch):  # noqa: F811
    from nous.cognitive.execution_ledger import ExecutionLedger

    w = await boxed(runner_env, tmp_path, [use("box_run", command="pytest -q")], [REPORT])
    await given(w)
    [run] = await runs(w)
    recorded = []
    real = ExecutionLedger.record
    monkeypatch.setattr(ExecutionLedger, "record", lambda self, *a: recorded.append(real(self, *a)) or recorded[-1])
    lines = "\n".join(f"tests/test_{n}.py::test_one PASSED [{n}]" for n in range(6000))
    long = RunResult(1, None, stream(lines[:40_000], lines[-60_000:], len(lines)), stream())
    w.box.answers = [ran(), ran(), ran(), long]
    _text, result = await _execute(w, run)
    assert result.ok
    [action] = [a for a in recorded if a.tool_name == "box_run"]
    assert action.exit_code == 1 and [r[0] for r in action.invocations] == ["pytest"]
    [answer] = [
        str(block["content"])
        for message in w.model.calls[1]["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]
    assert "Exit code: 1" in answer[-400:] and len(answer) < 32_000


@pg
async def test_a_run_keeps_a_file_by_hand_and_its_end_seals_its_try(runner_env, tmp_path, at_once):  # noqa: F811
    w = await boxed(runner_env, tmp_path, [use("box_keep", path="t1/r.txt")], [REPORT])
    row, _stamp = await given(w)
    [run] = await runs(w)
    w.box.answers = [ran(), ran(), ran(), b"r", b""]  # its start, the keep, its empty list
    _text, result = await _execute(w, run)
    assert result.ok, result.reason
    assert "Kept as" in str(w.model.calls[1]), w.model.calls[1]
    async with w.db.session() as s:
        [k] = (await s.execute(select(TeamTaskKeep).where(TeamTaskKeep.task_id == row.id))).scalars().all()
    assert (k.run_id, k.attempt, k.partial, k.sealed_at is not None) == (row.run_id, 0, False, True)
    assert [e["source"] for e in k.files] == ["t1/r.txt"]


@pg
async def test_a_box_that_is_down_ends_the_run_before_a_model_call(runner_env, tmp_path, at_once):  # noqa: F811
    w = await boxed(runner_env, tmp_path, [REPORT])
    await given(w)
    [run] = await runs(w)
    w.box.answers = [BoxDown("x")]
    _text, result = await _execute(w, run)
    assert not result.ok and "not answering" in result.reason and w.model.calls == []
    text, error = await assign(w, {**BOX, "member": "Other"}, on=tools(w, arrival_n=2))
    assert not error, text
    second = (await runs(w))[-1]
    team_task.set_box_start(None)
    _text, result = await _execute(w, second, "subtask-2")
    assert not result.ok and "this server has no sandbox" in result.reason and w.model.calls == []


def test_the_server_registers_them_with_its_database_and_clears_the_start_at_shutdown():
    source = inspect.getsource(main)
    assert "register_box_tools(dispatcher, settings, database, bus=bus)" in source
    assert "team_task.set_box_start(None)" in inspect.getsource(main.shutdown_components)


@pg
async def test_a_run_with_the_box_gets_its_rounds_and_calls(runner_env, tmp_path, at_once, monkeypatch):  # noqa: F811
    w = await boxed(runner_env, tmp_path, [REPORT])
    await given(w)
    [run] = await runs(w)
    seen = []
    real = w.env.runner.run_turn

    async def run_turn(**kwargs):
        seen.append((kwargs["max_tool_calls"], kwargs.get("max_rounds")))
        return await real(**kwargs)

    monkeypatch.setattr(w.env.runner, "run_turn", run_turn)
    await _execute(w, run)
    assert seen == [(team_task.BOX_CALLS, team_task.BOX_ROUNDS)] == [(80, 60)]


@pg
async def test_a_run_goes_on_for_its_rounds(runner_env, tmp_path, at_once):  # noqa: F811
    steps = [[use("box_run", command=f"echo {n}")] for n in range(12)]
    w = await boxed(runner_env, tmp_path, *steps, [REPORT], max_turns=3)
    await given(w)
    [run] = await runs(w)
    _text, result = await _execute(w, run)
    assert result.ok and len(w.model.calls) == 13


@pg
async def test_for_every_other_turn_the_tools_do_not_exist(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    runner = w.env.runner
    for ctx in (
        ExecutionContext(kind="interactive"),
        ExecutionContext(kind="scheduled", session_id="schedule-1"),
        member(("web_fetch",), team_task.TeamTask(uuid.uuid4(), ROOT_ID, 1, 1)),
    ):
        offered = runner._offered_tools(ctx, "task", is_subtask=False, tool_filter=None, refuse_active=False)
        assert not BOX_TOOLS & {tool["name"] for tool in offered}
        for name in BOX_TOOLS:
            refusal = runner._authorize_tool_call(ctx, name, BOX_TOOLS, "s", {})
            assert refusal is not None and "not available in this t" in refusal.text


async def test_timeout_during_collection_waits_for_outputs_before_returning():
    entered = asyncio.Event()
    release = asyncio.Event()
    kept = asyncio.Event()

    async def finish(_task, _run):
        entered.set()
        await release.wait()
        kept.set()

    team_task.set_box_start(Checked(Box()).start, finish=finish)
    running = asyncio.create_task(team_task.finish_box(TASK, TASK.task_id))
    await asyncio.wait_for(entered.wait(), 2)
    running.cancel()
    await asyncio.sleep(0)
    assert not running.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 2)
    assert kept.is_set()


async def test_final_keep_reads_only_the_listed_names_and_rechecks_access(tmp_path, at_once):
    box = Box(ran(), ran(), ran(), b"../outside\nreport.txt\nreport.txt\nother.txt\n", b"report", b"other")
    tools_ = Checked(box, workspace_dir=str(tmp_path))
    await tools_.start(TASK, [])
    key = tools_._tries[TASK.task_id].key
    await tools_.finish(TASK)
    out = f"t3/out/{key}"
    assert [c[0] for c in box.calls][3:] == [f"{out}.list", f"{out}/report.txt", f"{out}/other.txt"]
    folder = tmp_path / TASK.folder.path / "out"
    assert sorted(p.read_bytes() for p in folder.iterdir()) == [b"other", b"report"]
    await tools_.finish(TASK)  # a try ends once: nothing is read again
    assert len(box.calls) == 6
    tools_._places = box = Box(ran())
    await tools_.start(TASK, [])
    tools_.why = "this goal has stopped"
    with pytest.raises(box_tools._NotAllowed, match="stopped"):
        await tools_.finish(TASK)
    assert len(box.calls) == 3


async def test_automatic_keeps_share_the_budget_with_manual_keeps(tmp_path, at_once, monkeypatch):
    monkeypatch.setattr(box_tools, "KEPT_FILES", 2)
    monkeypatch.setattr(box_tools, "KEPT_BYTES", 5)
    tools_ = Checked(Box(ran()), workspace_dir=str(tmp_path))
    await tools_.start(TASK, [])
    tools_._places = Box(b"123")
    answer = await tools_.keep("t3/a", "a", _box=TASK)
    assert not answer.get("is_error"), answer
    tools_._places = Box(b"b\nc\nd\n", b"12", b"3", b"4")  # b fits; c and d are over the try's two files
    await tools_.finish(TASK)
    folder = tmp_path / TASK.folder.path / "out"
    assert sorted(p.name for p in folder.iterdir()) == ["kept-1-a", "kept-2-b"]
    # The next try of the task (a rerun) has limits of its own.
    tools_._places = Box(ran())
    await tools_.start(TASK, [])
    tools_._places = Box(b"c\n", b"3")
    await tools_.finish(TASK)
    assert sorted(p.name for p in folder.iterdir()) == ["kept-1-a", "kept-2-b", "kept-3-c"]


@posix
async def test_the_tools_and_the_server_together(tmp_path, at_once, monkeypatch):
    from nous.box import protocol
    from tests.test_box_server import Box as Server

    root, work = tempfile.mkdtemp(prefix="box", dir="/tmp"), tempfile.mkdtemp(prefix="box", dir="/dev/shm")
    server = Server(root, work)
    monkeypatch.setattr(protocol.Limits, "__init__", _small_limits(protocol.Limits.__init__))
    try:
        await asyncio.to_thread(server.start)
        tools_ = Checked(Places([BoxClient(server.sock)]), workspace_dir=str(tmp_path), tool_timeout=100)
        await tools_.start(TASK, [team_task.InputFile(b'Kettle: 12\nit\'s "q" $HOME')])
        text, error, _ = await call(tools_, command="pwd; cat in/input-1; echo; exit 4")
        assert not error and "/t3\n" in text and 'it\'s "q" $HOME' in text and text.endswith("Exit code: 4")
        assert not (await call(tools_, command="echo kept > r.txt"))[1]
        text, error, _ = await call(tools_, "box_keep", path="t3/r.txt")
        assert not error and (tmp_path / f"intentions/{ROOT_ID}/tasks/3/out/kept-1-r.txt").read_bytes() == b"kept\n"
        out = f"out/{tools_._tries[TASK.task_id].key}"
        command = f"mkdir -p {out} && cp r.txt {out}/result && echo result > {out}.list"
        assert not (await call(tools_, command=command))[1]
        tools_.left = 1
        await tools_.finish(TASK)
        assert (tmp_path / TASK.folder.path / "out/kept-2-result").read_bytes() == b"kept\n"
        tools_.left = 3600
        tools_.why = lambda n: "the goal is paused" if server.place()["running"] else None
        text, error, outcome = await asyncio.wait_for(call(tools_, command="sleep 60"), 10)
        assert error and outcome.uncertain and "the goal is paused" in text
    finally:
        server.end()
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)


@posix
async def test_a_keep_from_the_members_folder_and_the_goals_with_the_server(tmp_path, at_once, monkeypatch):
    """Two files of one name, the member's and the goal's, are told apart by ./ and ../; a link is not followed."""
    from nous.box import protocol
    from tests.test_box_server import Box as Server

    root, work = tempfile.mkdtemp(prefix="box", dir="/tmp"), tempfile.mkdtemp(prefix="box", dir="/dev/shm")
    server = Server(root, work)
    monkeypatch.setattr(protocol.Limits, "__init__", _small_limits(protocol.Limits.__init__))
    try:
        await asyncio.to_thread(server.start)
        tools_ = Checked(Places([BoxClient(server.sock)]), workspace_dir=str(tmp_path), tool_timeout=100)
        made = "mkdir -p t3 .home/p && echo member > t3/r.txt && echo goal > r.txt && echo home > .home/p/x"
        assert not (await call(tools_, command=f"{made} && ln -s ../r.txt t3/link", cwd="."))[1]
        out = tmp_path / TASK.folder.path / "out"
        for path, name, data in (
            ("./r.txt", "mine", b"member\n"),
            ("../r.txt", "goals", b"goal\n"),
            ("r.txt", "bare", b"goal\n"),
            ("../.home/p/x", "home", b"home\n"),
        ):
            text, error, _ = await call(tools_, "box_keep", path=path, name=name)
            assert not error, text
            [kept] = out.glob(f"kept-*-{name}")
            assert kept.read_bytes() == data, path
        for path in ("./link", "../t3/link"):
            text, error, _ = await call(tools_, "box_keep", path=path)
            assert error and "nothing was kept" in text, text
        text, error, _ = await call(tools_, "box_keep", path="../../r.txt")
        assert error and "needs a file below it" in text
    finally:
        server.end()
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)


@posix
async def test_with_no_room_a_run_starts_is_told_and_can_make_room(tmp_path, at_once, monkeypatch):
    from nous.box import protocol
    from tests.test_box_server import Box as Server

    root, work = tempfile.mkdtemp(prefix="box", dir="/tmp"), tempfile.mkdtemp(prefix="box", dir="/dev/shm")
    server = Server(root, work)
    floor = {"floor_mb": 0}
    monkeypatch.setattr(protocol.Limits, "__init__", _small_limits(protocol.Limits.__init__, floor))
    try:
        await asyncio.to_thread(server.start)
        tools_ = Checked(Places([BoxClient(server.sock)]), workspace_dir=str(tmp_path))
        text, _, _ = await call(tools_, command="mkdir -p t9/build; echo x > t9/build/a", cwd=".")
        assert text == "Exit code: 0"
        floor["floor_mb"] = 1 << 24
        block = await tools_.start(TASK, [team_task.InputFile(b"x")])
        assert "no room left" in block and "/work/g12/files/t3/in" not in block and "`mkdir -p t3`" in block
        for command in ("echo x", "mkdir -p t3", "rm -rf t9/build; echo x"):
            text, error, outcome = await call(tools_, command=command, cwd=".")
            assert error and "no room left" in text and not outcome.uncertain
        assert (await call(tools_, command="rm -rf t9/build", cwd="."))[0] == "Exit code: 0"
        floor["floor_mb"] = 0
        assert (await call(tools_, command="mkdir -p t3", cwd="."))[0] == "Exit code: 0"
        assert (await call(tools_, command="test ! -e ../t9/build"))[0] == "Exit code: 0"
        assert "no room left" not in await tools_.start(TASK, [])
    finally:
        server.end()
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)


def _small_limits(real, floor=None):
    def init(self, commands=2, floor_mb=0, work_floor_mb=0):
        real(self, commands, (floor or {}).get("floor_mb", floor_mb), work_floor_mb)

    return init


@pg
async def test_a_sandbox_member_needs_difficulty_too(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    unrated = {key: value for key, value in BOX.items() if key != "difficulty"}
    await refused(w, "give difficulty: simple, standard or hard", unrated)
    text, error = await assign(w, BOX, difficulty="hard")
    assert not error, text
    [row] = await rows(w)
    assert (row.difficulty, row.model_source) == ("hard", "difficulty") and "box_run" in row.tools


@pg
async def test_progress_extends_until_repeated_commands_force_a_partial_report(runner_env, tmp_path, at_once):  # noqa: F811
    commands = [[use("box_run", command=cmd)] for cmd in ("make build", "make test", "make test", "make test")]
    w = await boxed(runner_env, tmp_path, *commands)
    w.model.usage = {"input_tokens": 9900, "output_tokens": 100}
    text, error = await assign(w, BOX, token_cap=20_000)
    assert not error, text
    [run] = await runs(w)
    # Three setup calls, a failed build, a successful test, then the same test again.
    w.box.answers = [ran()] * 3 + [ran(1), ran(), ran(), b"STATUS.md\n", b"work in progress"]
    _, result = await _execute(w, run)
    [task] = await rows(w)
    assert (task.token_cap, task.extended_to, task.extensions) == (20_000, 30_000, 1)
    assert result.outcome == "incomplete_blocked"  # kept as partly done: the lead can go on with it
    assert [call[0] for call in w.box.calls].count("make test") == 2
    assert {"skip_thinking", "tool_choice"}.isdisjoint(w.model.calls[-1])
    assert str(w.model.calls[-1]["tail_notes"]).count("80% of this task") == 1
    row = await w.env.heart.subtasks.get(run.id)
    assert row.status == "completed" and row.metadata_["partial_cap"]
    assert row.report_jsonb["cap"] == 30_000 and row.report_jsonb["tokens"] == 40_000
    assert "STATUS.md" in str(row.report_jsonb["files"])
    status, failed = await tools(w).team_status()
    assert not failed and "stopped at its token cap, partial report" in status


@pg
@pytest.mark.parametrize("minutes", [True, 0, -1, 1.5, "180", None])
async def test_minutes_must_be_positive_whole_minutes(runner_env, tmp_path, minutes):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    await refused(w, "minutes must be", BOX, minutes=minutes)


@pg
async def test_team_minutes_are_for_sandbox_and_server_only(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    await refused(w, "sandbox or Server", OUT, minutes=120)
    await refused(w, "sandbox or Server", PRIVATE, minutes=120)


@pg
async def test_team_minutes_override_the_spawn_limit_and_pause_stops_a_command(runner_env, tmp_path, at_once):  # noqa: F811
    from nous.handlers.subtask_worker import start_timeout

    w = await boxed(runner_env, tmp_path, subtask_max_timeout=900)
    assert w.env.settings.team_task_max_minutes == 180
    text, error = await assign(w, BOX, minutes=400)
    assert not error and "cut" in text and "180 minutes" in text, text
    [row] = await rows(w)
    await set_run(w, row.run_id, started_at=datetime.now(UTC) - timedelta(hours=2))
    [run] = await runs(w)
    assert start_timeout(run, w.env.settings) == run.timeout_seconds == 10800
    stamp = ExecutionContext.for_subtask(run, "subtask-1").team_task
    assert 3500 < (await w.tools.access(stamp)).left <= 3600
    status, error = await tools(w, arrival_n=2).team_status()
    assert not error and "time 120.0 of 180 min" in status, status
    w.box.answers = [forever]
    running = asyncio.create_task(call(w.tools, ctx=_context(w, stamp), command="sleep 900", timeout=900))
    async with asyncio.timeout(5):
        while not w.box.calls:
            await asyncio.sleep(0.01)
    await set_goal(w, state="paused", pause_reason="owner")
    text, error, outcome = await asyncio.wait_for(running, 10)
    assert error and "paused" in text and outcome.uncertain and w.box.ended == 1


@pg
@pytest.mark.parametrize("minutes", [90, 180])
async def test_team_minutes_scale_rounds_calls_and_warn(runner_env, tmp_path, at_once, monkeypatch, minutes):  # noqa: F811
    w = await boxed(runner_env, tmp_path, [REPORT])
    assert not (await assign(w, BOX, minutes=minutes))[1]
    [run] = await runs(w)
    run.started_at = datetime.now(UTC) - timedelta(seconds=minutes * 60 - 899)
    seen = []
    real = w.env.runner.run_turn

    async def run_turn(**kwargs):
        seen.append((kwargs["max_tool_calls"], kwargs["max_rounds"], kwargs["token_cap"]))
        return await real(**kwargs)

    monkeypatch.setattr(w.env.runner, "run_turn", run_turn)
    await _execute(w, run)
    assert seen == [(minutes * 4 // 3, minutes, (await rows(w))[0].token_cap)]
    prompt = str(w.model.calls[0])
    assert f"You have {minutes} minutes" in prompt
    assert prompt.count("Fifteen minutes or less remain") == 1


@pg
async def test_team_minutes_survive_wait_and_retry(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_assign import finish

    w = await boxed(runner_env, tmp_path)
    lead = tools(w)
    assert not (await assign(w, OUT, member="Ann", on=lead))[1]
    assert not (await assign(w, BOX, after=[1], minutes=135, on=lead))[1]
    assert "time 0 of 135 min" in (await lead.team_status())[0]
    w.env.settings.team_task_max_minutes = 90
    await finish(w, (await runs(w))[0])
    assert "was started" in await lead.start_ready()
    run = (await runs(w))[-1]
    assert run.timeout_seconds == 135 * 60
    await finish(w, run, status="failed", final_outcome="timed_out")
    w.env.settings.team_task_max_minutes = 240
    lead = tools(w, arrival_n=2)
    assert "time limit reached" in (await lead.team_status())[0]
    text, error = await assign(w, BOX, on=lead, task=2)
    assert not error, text
    assert len(await runs(w)) == 3 and (await runs(w))[-1].timeout_seconds == 135 * 60


@pg
async def test_team_minutes_survive_a_revised_brief(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_assign import CLEAN, FOUND

    w = await boxed(runner_env, tmp_path)
    lead = tools(w, client=Client(FOUND, CLEAN))
    assert not (await assign(w, BOX, minutes=140, on=lead))[1]
    assert not await runs(w)
    text, error = await assign(w, BOX, task=1, brief="Build it.", on=lead)
    assert not error, text
    [run] = await runs(w)
    assert run.timeout_seconds == 140 * 60


@pg
async def test_team_minutes_leave_time_for_a_partial_report(runner_env, tmp_path, at_once):  # noqa: F811
    partial = use("submit_final_report", status="partial", summary="I built the program. " * 3, unchecked="Tests")
    w = await boxed(runner_env, tmp_path, [partial])
    assert not (await assign(w, BOX, minutes=180))[1]
    [run] = await runs(w)
    run.started_at = datetime.now(UTC) - timedelta(seconds=10800 - team_task.REPORT_SECONDS + 1)
    text, result = await _execute(w, run)
    assert result.outcome == "incomplete_blocked" and "limit reached (time)" in text
    saved = await w.env.heart.subtasks.get(run.id)
    assert saved.report_jsonb["stopped_by"] == "time" and saved.report_jsonb["unchecked"] == "Tests"
    assert "limit reached: time" in (await tools(w, arrival_n=2).team_status())[0]


@pg
async def test_a_short_wish_keeps_the_usual_hour(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    assert not (await assign(w, BOX, minutes=5))[1]
    assert (await runs(w))[0].timeout_seconds == 3600


async def test_a_few_failed_checks_do_not_end_a_long_task(monkeypatch):
    from nous.handlers import subtask_executor as executor

    real = asyncio.wait
    monkeypatch.setattr(executor.asyncio, "wait", lambda tasks, timeout=None: real(tasks, timeout=0.01))
    answers = []

    class Runs:
        async def team_run_active(self, _):
            answer = answers.pop(0) if answers else True
            if answer is None:
                raise OSError("the database is away")
            return answer

    async def work():
        while answers:
            await asyncio.sleep(0.01)
        return "done"

    answers[:] = [True, None, None, True, None, None, True]
    assert await executor._timed_turn(Runs(), None, work) == "done"
    for end in ([True, None, None, None, True, True, True], [True, False, True, True, True]):
        answers[:] = end
        with pytest.raises(team_task.TeamTaskError):
            await executor._timed_turn(Runs(), None, work)


def test_task_assign_time_schema():
    schema = TASK_ASSIGN_SCHEMA["input_schema"]
    assert "minutes" not in schema["required"]
    assert schema["properties"]["minutes"] == {
        "type": "integer",
        "minimum": 60,
        "description": "Optional time for a sandbox or Server task, from 60 up to the owner's limit. "
        "Use for long builds, full test runs and long dry runs. Leave out for research or ratings.",
    }
