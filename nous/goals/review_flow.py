"""The team review as a step before done (codex-tasks/TEAM-REVIEW-FLOW-BUILD-2026-12-16.md, decision 65de7f90).

The lead of a team goal declares the finished work ready (``ready_for_review``). The harness freezes it: the goal's
intent, the lead's summary, a hashed copy of every named output and of each file the owner attached to the goal, and
the commits it names. A reviewer and a critic then review that frozen candidate. Findings go back to the team, and
the lead declares the fixed work ready again. A done claim needs a current PASS. Sends are not gated, and solo goals
are unchanged.

The cycle helpers run in the caller's transaction with the session and goal rows already locked (the goals code's
order: session, then goal, then cycle). Nothing here commits. The switch and the model are read live, never cached.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, BinaryIO

from sqlalchemy import Date, cast, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nous import team_task
from nous.goals import pacing
from nous.goals.team_work import BLOCKED, CANCELLED, COULD_NOT, DONE, DROPPED, FAILED, WAITING, TaskView
from nous.storage.models import (
    Goal,
    GoalJournal,
    GoalReview,
    GoalReviewCycle,
    GoalReviewItem,
    GoalSession,
    Subtask,
    TeamTask,
)

LIVE = ("queued", "frozen", "running")
# workspace/.nous-reviews/<goal>/<review>/: the frozen copies. A hidden name, so no turn held to its folders writes or
# reads there (write_file, the lineage shell, the owner's extra folders, a member's folder, a task's inputs).
# shortcut: bash with a goal's "run any command" grant, and the owner's chat, run as this user and can still write
# here; a copy they change fails its hash (stale, never read), until H1 step B runs bash as another user.
REVIEWS_DIR = ".nous-reviews"
OUTPUTS_MAX = 40  # locators one call may name
FILES_MAX = 200  # files of a candidate, folders expanded
BYTES_MAX = 64 * 1024 * 1024  # bytes of a candidate, all files together
COMMITS_MAX = 5
_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
EXCLUDED_WHY = "the owner's designated delivery: it is judged by its receipt, not by the review"
NAME_MAX = 255  # brain.goal_review_items.name
_TASK_N = re.compile(r"[1-9][0-9]{0,8}")
ENDED_RUNS = frozenset({FAILED, CANCELLED, COULD_NOT})  # a run that will not go on by itself
_DIR_OPEN = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


def enabled(settings: Any) -> bool:
    """The owner's switch, read now (``Settings.goal_review_enabled``, live)."""
    return bool(settings.goal_review_enabled)


# ---- cycles ------------------------------------------------------------------------------------------------------


def applicable_day(settings: Any, goal: Goal, row: GoalSession | None, now: datetime) -> date | None:
    """The day a goal's work belongs to: None for a one-off goal; for a daily goal the session's day
    (``session_day``), with no session today's."""
    if goal.daily_at_minute is None:
        return None
    if row is not None:
        return row.sched_date or pacing.session_day(settings, row.started_at)
    return pacing.session_day(settings, now)


def session_day(settings: Any) -> Any:
    """A session's day in SQL, as ``applicable_day`` reads one: its stored day, else (a session started while the goal
    ran once, or before migration 150) the date it started in the pacing zone, in UTC with pacing off. The one rule of
    which sessions a daily cycle takes in, checks and ends."""
    tz = pacing.zone(settings)
    started = func.timezone("UTC" if tz is None else tz.key, GoalSession.started_at)
    return func.coalesce(GoalSession.sched_date, cast(started, Date))


HELD_FOR_OWNER = (
    "The review is held for the owner. Only the Goals screen can restart fixing when available. "
    "Do not ask for a reply. Record other needs in a goal note and end this turn."
)


async def current_cycle(s: AsyncSession, agent_id: str, goal_id: uuid.UUID) -> GoalReviewCycle | None:
    """The goal's current cycle, locked."""
    return await s.scalar(
        select(GoalReviewCycle)
        .where(
            GoalReviewCycle.agent_id == agent_id,
            GoalReviewCycle.goal_id == goal_id,
            GoalReviewCycle.current.is_(True),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def stale_live(s: AsyncSession, cycle: GoalReviewCycle) -> None:
    """A queued, frozen or running review of ``cycle`` is stale: its candidate changed under it. Never a failure."""
    await s.execute(
        update(GoalReview)
        .where(
            GoalReview.agent_id == cycle.agent_id,
            GoalReview.goal_id == cycle.goal_id,
            GoalReview.cycle_n == cycle.n,
            GoalReview.state.in_(LIVE),
        )
        .values(state="stale", updated_at=func.now())
        .execution_options(synchronize_session=False)
    )


async def bump_rev(s: AsyncSession, cycle: GoalReviewCycle, now: datetime) -> None:
    """The cycle's work changed: ``rev`` and ``version`` up, and a live review is stale."""
    cycle.rev += 1
    cycle.version += 1
    cycle.updated_at = now
    await stale_live(s, cycle)


async def ensure_cycle(
    s: AsyncSession, settings: Any, store: Any, goal: Goal, row: GoalSession, *, opened_by: str, now: datetime
) -> GoalReviewCycle | None:
    """The applicable cycle of ``goal`` (session and goal locked by the caller), locked, created when it has none:
    cycle 1 of a one-off goal, or the cycle of the session's day for a daily goal. A day that has a cycle is never
    reopened: that cycle is returned whatever its state. None for a day before the current cycle's day. A past day's
    open or held cycle is ended by ``review_runs.close_day`` (``store`` writes its journal line). The build
    tasks no cycle holds yet (given out while the review was off, or before it existed) of every session of the goal
    (of a daily goal: of the cycle's day) join the current cycle, which changes its work once (``bump_rev``)."""
    agent_id = goal.agent_id
    day = applicable_day(settings, goal, row, now)
    cur = await current_cycle(s, agent_id, goal.id)
    cycle = cur if cur is not None and cur.sched_date == day else None
    if cycle is None and day is not None:
        cycle = await day_cycle(s, agent_id, goal.id, day)
        if cycle is None and cur is not None and cur.sched_date is not None and day < cur.sched_date:
            return None
    if cycle is None:
        if cur is not None:  # the day is over, or the goal changed between one-off and daily
            from nous.goals import review_runs  # it imports this module: kept local

            # A day's open or held cycle ends as every day does: its journal line and its owner notice.
            if not await review_runs.close_day(s, settings, store, goal, cur, now):
                cur.current = False
                if cur.state in ("open", "held"):
                    cur.state = "closed"
                    await stale_live(s, cur)
                cur.version += 1
                cur.updated_at = now
            await s.flush()  # the current flag is cleared before the next row (partial unique index)
        n = await s.scalar(
            select(func.coalesce(func.max(GoalReviewCycle.n), 0) + 1).where(
                GoalReviewCycle.agent_id == agent_id, GoalReviewCycle.goal_id == goal.id
            )
        )
        cycle = GoalReviewCycle(
            agent_id=agent_id,
            goal_id=goal.id,
            n=n,
            current=True,
            version=0,
            rev=0,
            state="open",
            sched_date=day,
            producer_session_id=row.id,
            activated_at=now,
            opened_by=opened_by,
            carried=[],
        )
        s.add(cycle)
        await s.flush()
    if cycle.current:
        sessions = select(GoalSession.id).where(GoalSession.agent_id == agent_id, GoalSession.goal_id == goal.id)
        if cycle.sched_date is not None:
            sessions = sessions.where(session_day(settings) == cycle.sched_date)
        joined = await s.execute(
            update(TeamTask)
            .where(
                TeamTask.agent_id == agent_id,
                TeamTask.goal_id == goal.id,
                TeamTask.session_id.in_(sessions),
                TeamTask.cycle_n.is_(None),
                TeamTask.purpose == "build",
            )
            .values(cycle_n=cycle.n)
            .execution_options(synchronize_session=False)
        )
        if joined.rowcount:
            await bump_rev(s, cycle, now)
    return cycle


async def cycle_tasks(s: AsyncSession, cycle: GoalReviewCycle) -> list[tuple[int, TaskView]]:
    """The build tasks of ``cycle``, across its sessions, each with its session's number, in order."""
    rows = await s.execute(
        select(GoalSession.n, TeamTask, Subtask)
        .join(GoalSession, GoalSession.id == TeamTask.session_id)
        .outerjoin(Subtask, Subtask.id == TeamTask.run_id)
        .where(
            TeamTask.agent_id == cycle.agent_id,
            TeamTask.goal_id == cycle.goal_id,
            TeamTask.cycle_n == cycle.n,
            TeamTask.purpose == "build",
        )
        .order_by(GoalSession.n, TeamTask.n)
        .execution_options(populate_existing=True)
    )
    return [(n, TaskView(task, run)) for n, task, run in rows]


def finished_replacements(views: Sequence[TaskView]) -> dict[int, int]:
    """Map each failed or blocked task in a session to its newest finished replacement.

    Follow only links to earlier tasks. Walking backwards lets a finished redo settle several failed
    attempts, but never an open, retryable or dropped one.
    """
    eligible = {
        v.task.n
        for v in views
        if v.task.dropped_at is None and (v.state in ENDED_RUNS or v.task.not_started == BLOCKED)
    }
    replacements: dict[int, int] = {}
    for view in sorted(views, key=lambda v: v.task.n, reverse=True):
        n, parent = view.task.n, view.task.continues_n
        if parent is None or parent >= n or parent not in eligible or view.task.not_started == DROPPED:
            continue
        done = n if view.state == DONE else replacements.get(n)
        if done is not None:
            replacements[parent] = max(done, replacements.get(parent, 0))
    return replacements


AFTER_MAX = 4
STOPPED = ("found", "found_twice")


class InputProblem(ValueError):
    def __init__(self, message: str, *, missing_redo: int | None = None):
        super().__init__(message)
        self.missing_redo = missing_redo


def dropped(task: TeamTask) -> bool:
    return task.dropped_at is not None or task.not_started == DROPPED


def usable(view: TaskView) -> bool:
    return not dropped(view.task) and (view.state == DONE or view.open or view.task.not_started == WAITING)


def _listed_task(view: TaskView) -> str:
    task = view.task
    if dropped(task):
        return f"task {task.n} was dropped"
    if task.not_started in STOPPED or task.not_started == BLOCKED:
        return f"task {task.n} was {'blocked' if task.not_started == BLOCKED else 'stopped'}"
    return f"task {task.n} is {task.not_started or view.state}"


class TaskHistory:
    """One session, with only links to earlier tasks. A redo may split into several parts."""

    def __init__(self, views: Sequence[TaskView]):
        self.by_n = {v.task.n: v for v in sorted(views, key=lambda v: v.task.n)}
        self.children: dict[int, list[TaskView]] = {}
        for n, view in self.by_n.items():
            parent = view.task.continues_n
            if parent is not None and parent < n:
                self.children.setdefault(parent, []).append(view)

    def ancestors(self, n: int) -> Iterator[TaskView]:
        while (parent := self.by_n[n].task.continues_n) is not None and parent < n and parent in self.by_n:
            yield self.by_n[parent]
            n = parent

    def under(self, n: int) -> list[TaskView]:
        found = {n}
        below = []
        for number, view in self.by_n.items():
            parent = view.task.continues_n
            if parent is not None and parent < number and parent in found:
                found.add(number)
                below.append(view)
        return below

    def newest_usable(self, n: int) -> TaskView | None:
        return next((v for v in reversed(self.under(n)) if usable(v)), None)

    def follow_up(self, task: TeamTask) -> bool:
        return any(v.state != DONE and v.task.n in task.after for v in self.ancestors(task.n))

    def inherited_after(self, task: TeamTask, online: bool) -> list[int]:
        """Take the first usable result of each split, never a redo of the requesting task itself."""
        skip = {task.n, *(v.task.n for v in self.under(task.n))}
        own = f"continues={task.n} with your own after"

        def children(n: int) -> list[TaskView]:
            return [v for v in self.children.get(n, ()) if v.task.n not in skip]

        def not_plain(n: int) -> InputProblem:
            listing = ", ".join(_listed_task(v) for v in self.under(n))
            return InputProblem(f"task {n}'s redo history is not a plain chain; give your own after ({own}): {listing}")

        inherited: list[int] = []
        for original in task.after:
            pending = deque([original])
            parts = []
            missing = None
            while pending:
                n = pending.popleft()
                view = self.by_n.get(n)
                if view is None:
                    raise InputProblem(f"task {n} is missing. Use continues with your own after")
                if n != original and (view.task.not_started in STOPPED or self.follow_up(view.task)):
                    raise not_plain(original)
                if usable(view):
                    parts.append(n)
                elif view.state in ENDED_RUNS or view.task.not_started == BLOCKED:
                    redos = children(n)
                    if any(dropped(v.task) and children(v.task.n) for v in redos):
                        raise not_plain(original)
                    live = [v.task.n for v in redos if not dropped(v.task)]
                    if not live and missing is None:
                        missing = view  # another branch may still require the full listing
                    pending.extend(live)
                else:
                    raise InputProblem(f"task {n} was stopped: revise it, or use continues with your own after")
            if missing is not None:
                reason = "was blocked" if missing.task.not_started == BLOCKED else missing.state
                raise InputProblem(
                    f"task {missing.task.n} {reason} and has no redo: redo it, or use continues with your own after",
                    missing_redo=missing.task.n,
                )
            inherited.extend(sorted(parts))
        inherited = list(dict.fromkeys(inherited))
        if len(inherited) > AFTER_MAX:
            raise InputProblem(
                f"the split needs {len(inherited)} inputs. Use continues with your own after of at most {AFTER_MAX}"
            )
        for n in inherited:
            if online and self.by_n[n].task.side != "out":
                raise InputProblem(
                    f"task {n} does not go online, and a task that goes online waits only on such tasks: "
                    f"use {own}, of tasks that go online"
                )
        return inherited

    def way_out(self, task: TeamTask, review_on: bool) -> str:
        """A revision keeps its dead input. Tell the lead how a new task can get a usable input instead."""
        if task.not_started != "found" or not self.dead_input(task):
            return ""
        drop = f", or drop it with task_drop(task={task.n})" if review_on else ""
        try:
            self.inherited_after(task, task.side == "out")
        except InputProblem as exc:
            if (first := exc.missing_redo) is not None:
                return f": first redo task {first} with continues={first}, then this one with continues={task.n}{drop}"
            return f": redo it with continues={task.n} and your own after{drop}"
        return f": redo it with continues={task.n}{drop}"

    def dead_input(self, task: TeamTask) -> bool:
        return any(n in self.by_n and not usable(self.by_n[n]) for n in task.after)

    def unready(
        self, views: Sequence[TaskView], review_on: bool, *, earlier: int | None = None, omit: TaskView | None = None
    ) -> list[str]:
        settled = finished_replacements(views)
        return [
            self.unready_line(v, review_on, earlier)
            for v in views
            if v is not omit and not dropped(v.task) and v.task.n not in settled and v.state != DONE
        ]

    def unready_line(self, view: TaskView, review_on: bool, earlier: int | None = None) -> str:
        """Explain one unsettled task, qualifying numbers of a previous session."""
        task = view.task
        suffix = "" if earlier is None else f" of session {earlier}"
        name = f"task {task.n}{suffix}"
        session = "" if earlier is None else f"session={earlier}, "
        drop = f"task_drop({session}task={task.n}, why=...)"
        if task.not_started == WAITING:
            return f"{name} is waiting for the tasks it comes after"
        if task.not_started == BLOCKED:
            start = f"{name} was never started, as a task it came after did not finish"
        elif task.not_started in STOPPED:
            start = f"{name} was not started: the check stopped it"
        elif view.state in ENDED_RUNS:
            start = f"{name} is {view.state}"
        else:
            return f"{name} is {view.state}"
        if redo := self.newest_usable(task.n):
            line = f"{start}: its redo, task {redo.task.n}{suffix}, is {redo.task.not_started or redo.state}"
            return line + (f"; drop this one with {drop}" if review_on and redo.state == DONE else "")
        if earlier is not None:
            return f"{start}: drop it with {drop} and give its work out again" if review_on else start
        if task.not_started in STOPPED:
            if task.not_started == "found_twice" and review_on and self.dead_input(task):
                return f"{start}: drop it with {drop}"
            return start + self.way_out(task, review_on)
        return f"{start}: redo it with continues" + (f", or drop it with {drop}" if review_on else "")


def unready(tasks: Sequence[tuple[int, TaskView]], session_n: int, *, review_on: bool = True) -> list[str]:
    """One line per unsettled task. Only finished replacements settle failed or blocked work."""
    by_session: dict[int, list[TaskView]] = {}
    for n, view in tasks:
        by_session.setdefault(n, []).append(view)
    problems = []
    for n, views in by_session.items():
        earlier = None if n == session_n else n
        problems.extend(TaskHistory(views).unready(views, review_on, earlier=earlier))
    return problems


def work_hash(tasks: Sequence[tuple[int, TaskView]]) -> str:
    """The identity of the cycle's build work: each task's run, how it ended and the hash of its result. A task
    joined, run again or ended otherwise changes it, though ``rev`` may not move."""
    return _sha(
        [
            [
                n,
                v.task.n,
                str(v.task.run_id),
                v.task.not_started,
                v.task.lost_runs,
                None if v.run is None else [v.run.status, v.run.final_outcome, _sha(v.run.result or "")],
            ]
            for n, v in tasks
        ]
    )


def work_keys(tasks: Sequence[tuple[int, TaskView]]) -> list[list[int]]:
    """The tasks of the work as (session n, task n): which ones ``work_hash`` was taken over."""
    return [[n, v.task.n] for n, v in tasks]


def producers(tasks: Sequence[tuple[int, TaskView]]) -> set[tuple[str, str]]:
    """(root, task number) of each build task of the work that ran: the task folders an output may be in."""
    return {(str(v.task.root_id), str(v.task.n)) for _n, v in tasks if v.task.run_id is not None}


# ---- the candidate -----------------------------------------------------------------------------------------------


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def intent(goal: Goal) -> dict[str, Any]:
    """What the review judges against: the owner's title, objective and done-when verbatim, and the one action left
    out of scope, the handoff of the owner's designated delivery that its receipt confirms. Only that action: the text
    of its plan step (which the lead may write), what the step makes and its prerequisites stay work to review. The
    lead cannot change it."""
    excluded = []
    rule = goal.delivery_rule
    if rule:
        action = f"sending the kept file {rule.get('artifact_path', '')} to the owner's Telegram chat"
        excluded.append({"step_id": rule.get("step_id"), "action": action, "why": EXCLUDED_WHY})
    return {"title": goal.title, "objective": goal.objective, "done_when": goal.done_when, "excluded": excluded}


def intent_hash(goal: Goal) -> str:
    return _sha(intent(goal))


class NotReady(ValueError):
    """A candidate the harness will not freeze; the text says why, in words the lead can act on."""


def commits_of(raw: Any, goal: Goal) -> list[dict[str, str]]:
    """The commits a candidate names, each {repo, base, head} with full SHAs, of a repository of the goal. A SHA names
    fixed content, so it is never resolved again; it is the lead's word until the harness checks it on the code host
    when the review starts (``review_runs.collect``)."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > COMMITS_MAX:
        raise NotReady(f"commits must be a list of at most {COMMITS_MAX} objects")
    repos = {str(r).lower() for r in [*(goal.sandbox_repositories or []), *(goal.sandbox_made or [])]}
    commits = []
    for item in raw:
        if not isinstance(item, Mapping) or set(item) != {"repo", "base", "head"}:
            raise NotReady("each commit is {repo, base, head}")
        repo, base, head = (item[k] for k in ("repo", "base", "head"))
        if not isinstance(repo, str) or not _REPO.fullmatch(repo) or repo.lower() not in repos:
            raise NotReady(f"{str(repo)[:100]!r} is not a repository of this goal")
        if not all(isinstance(x, str) and _SHA.fullmatch(x) for x in (base, head)):
            raise NotReady("base and head must be full 40-character commit SHAs, lower case")
        commits.append({"repo": repo, "base": base, "head": head})
    return commits


def _goal_folder(path: str, made_by: set[tuple[str, str]], which: str) -> tuple[str, ...]:
    """``path`` as its parts, when it is under the folder of a build task of this work that ran
    (intentions/<root>/tasks/<n>/), not in its inputs. The shared folder and other folders are not a task's work.
    ``which`` names it in a refusal ("output 2"): a path is never said back, a name in it may hold a secret."""
    parts = tuple(p for p in path.split("/") if p)
    if (
        len(parts) < 4
        or parts[0] != team_task.ROOTS_DIR
        or parts[2] != team_task.TASKS_DIR
        or not _TASK_N.fullmatch(parts[3])
        or (parts[1], parts[3]) not in made_by
    ):
        raise NotReady(f"{which}: an output must be under intentions/<root>/tasks/<n>/ of a task of this work that ran")
    if len(parts) > 4 and parts[4].casefold() == team_task.INPUTS_DIR:
        raise NotReady(f"{which}: a task's inputs/ are what it was given, not what it made")
    for part in parts:
        team_task._check_path_part(part)
    return parts


def _scan_error(error: OSError) -> None:
    raise NotReady(f"a folder of the outputs cannot be read ({type(error).__name__})")


def _listed(workspace: Path, outputs: Sequence[str], made_by: set[tuple[str, str]]) -> list[str]:
    """The files ``outputs`` name, folders (ending in /) expanded, hidden names and links left out, in a stable
    order. Raises NotReady for a path outside the work, a missing file, an empty or unreadable folder, a name too long
    or two names that differ only in case."""
    files: list[str] = []
    for n, path in enumerate(outputs, 1):
        parts = _goal_folder(path, made_by, f"output {n}")
        try:
            target = team_task._unlinked(workspace, parts)
        except team_task.PathRefused as refused:
            raise NotReady(f"output {n}: {refused}") from None
        if not path.endswith("/"):
            if not target.is_file():
                raise NotReady(f"output {n}: there is no such file")
            files.append("/".join(parts))
            continue
        found = []
        for at, folders, names in os.walk(target, onerror=_scan_error):  # a link to a folder is not followed
            folders[:] = [
                f
                for f in folders
                if team_task._plain_name(f)
                and not (Path(at) == target and len(parts) == 4 and f.casefold() == team_task.INPUTS_DIR)
            ]
            found += [
                Path(at, name).relative_to(workspace).as_posix()
                for name in names
                if team_task._plain_name(name) and not os.path.islink(os.path.join(at, name))
            ]
        if not found:
            raise NotReady(f"output {n}: the folder has no files")
        files += sorted(found)
    files = list(dict.fromkeys(files))
    if len(files) > FILES_MAX:
        raise NotReady(f"the outputs are {len(files)} files, more than {FILES_MAX}: name fewer")
    check_names(files)
    return files


def check_names(files: Sequence[str]) -> None:
    """Raises NotReady for a name longer than an item's name may be, or two that differ only in case, naming them by
    their place in ``files``, never by their names."""
    if long := next((n for n, f in enumerate(files, 1) if len(f) > NAME_MAX), None):
        raise NotReady(f"file {long} of the outputs: its path is longer than {NAME_MAX} characters")
    folded: dict[str, int] = {}
    for n, name in enumerate(files, 1):
        if (other := folded.setdefault(name.casefold(), n)) != n:
            raise NotReady(f"files {other} and {n} of the outputs differ only in case: rename one")


def locators(outputs: Sequence[str]) -> list[dict[str, str]]:
    """The outputs as named, typed and normalized, sorted: what the lead selected is part of the candidate."""
    return sorted(
        (
            {"kind": "folder" if o.endswith("/") else "file", "path": "/".join(p for p in o.split("/") if p)}
            for o in outputs
        ),
        key=lambda loc: (loc["path"], loc["kind"]),
    )


def _hash_file(workspace: Path, name: str, which: str, sink: Any = None, cap: int | None = None) -> tuple[str, int]:
    """The sha256 and size of a file read with no link, copied into ``sink``. An output past BYTES_MAX is refused; with
    ``cap`` (an owner's file: the size it was attached with) the read stops at the first chunk past it, which the hash
    and size still take in, so a file that grew never matches."""
    digest, size = hashlib.sha256(), 0
    try:
        target = team_task._unlinked(workspace, name.split("/"))
        with team_task._opened_file(workspace, target, single=True) as source:  # a hard link is not the task's own
            while chunk := source.read(256 * 1024):
                size += len(chunk)
                if size > BYTES_MAX and cap is None:
                    raise NotReady(f"the outputs hold more than {BYTES_MAX // (1024 * 1024)} MB: name fewer")
                digest.update(chunk)
                if sink is not None:
                    sink.write(chunk)
                if cap is not None and size > cap:
                    break
    except team_task.PathRefused as refused:
        raise NotReady(f"{which}: {refused}") from None
    return digest.hexdigest(), size


@dataclass(frozen=True)
class Item:
    name: str
    sha256: str
    size: int
    snapshot_path: str


def snapshot_dir(goal_id: uuid.UUID, review_id: uuid.UUID) -> str:
    return f"{REVIEWS_DIR}/{goal_id}/{review_id}"


# ---- the owner's files -------------------------------------------------------------------------------------------

ATTACHMENTS_DIR = "ATTACHMENTS"  # review_judge.ATTACHMENTS: the frozen copies of the goal's attached files
# A text file larger than this is not read: about 100 read_goal_file pages of 20,000 characters. Above the 1 MB an
# upload may be (read_file's limit), so every text file the owner can attach today is read.
ATTACHMENT_TEXT_MAX = 2 * 1024 * 1024
EXTRACTED = ".txt"  # a PDF's text, frozen beside it as ATTACHMENTS/<id>.pdf.txt
_ATTACHED = re.compile(r"[0-9a-f]{16}\.(png|jpg|pdf|txt|md|csv|json)")  # attachments.add's names
_TEXT_SUFFIXES = ("txt", "md", "csv", "json")  # attachments.TEXT_TYPES
BOUND = ("id", "name", "media_type", "bytes", "path")  # what a review binds of each attached file, beside its hash


def attachment_list(goal: Goal) -> list[dict[str, Any]]:
    """The goal's attached files (``brain.goals.attachments``) as a review binds them, in their order: id, the owner's
    name for it, type, size and path. The stored list is data: a file is taken only from the goal's own folder, by
    the name ``attachments.add`` gives it. Raises NotReady for any other, by its place, never its name."""
    folder = f"goals/{goal.id}/attachments/"
    listed = []
    for n, item in enumerate(goal.attachments or [], 1):
        path, file_id = str(item.get("path", "")), str(item.get("id", ""))
        leaf = path[len(folder) :] if path.startswith(folder) else ""
        if not _ATTACHED.fullmatch(leaf) or leaf.split(".")[0] != file_id:
            raise NotReady(
                f"the owner's attached file {n} is not in the goal's own folder: the owner attaches it again"
            )
        listed.append(
            {
                "id": file_id,
                "name": str(item.get("name", "")),
                "media_type": str(item.get("media_type", "")),
                "bytes": int(item.get("bytes", 0)),
                "path": path,
                "added_sha256": item.get("sha256"),  # None for a file attached before it was kept
            }
        )
    return listed


def attachment_name(entry: Mapping[str, Any]) -> str:
    """The frozen name of an attached file: ``ATTACHMENTS/<id>.<ext>``, never the owner's name for it."""
    return f"{ATTACHMENTS_DIR}/{str(entry['path']).rsplit('/', 1)[-1]}"


def freeze_attachments(
    workspace_dir: str, listed: Sequence[Mapping[str, Any]], goal_id: uuid.UUID, review_id: uuid.UUID, limit: int
) -> tuple[list[Item], list[dict[str, Any]]]:
    """Copy each attached file (``attachment_list``) into the review's own folder as ``attachment_name``, hashing the
    bytes copied, and return the items and the manifest that binds them: each file's ``BOUND`` fields, its sha256
    and whether a role can read its ``text``: a text type of at most ATTACHMENT_TEXT_MAX, or a PDF whose every page
    gives text or is blank, which is frozen beside it as one more item (``extracted``: its name and sha256). A file a
    role cannot judge by says what it is (``unreadable``), and holds the review (``review_runs.unreadable_problem``):
    one with no text a role can read, or, with the owner's ``problem`` to fix, one whose bytes are not those attached
    (its size, the sha256 a row since attachments.add keeps, or a text file the upload would refuse) or one past
    ``limit`` bytes of the goal's files together (the owner's ``goal_attachments_total_mb``; the outputs have
    BYTES_MAX of their own). Blocking; the caller drops the snapshot when it raises NotReady."""
    if not listed:
        return [], []
    from nous.goals.attachments import sniff  # here: attachments imports the store, which imports this module

    workspace = Path(workspace_dir).resolve()
    folder = _plain_dir(workspace, [*snapshot_dir(goal_id, review_id).split("/"), ATTACHMENTS_DIR], make=True)
    assert folder is not None
    items, manifest, total = [], [], 0
    for n, entry in enumerate(listed, 1):
        name = attachment_name(entry)
        target = folder / name.rsplit("/", 1)[1]
        with create_file(workspace, target) as sink:
            sha, size = _hash_file(
                workspace, str(entry["path"]), f"the owner's attached file {n}", sink, entry["bytes"]
            )
        total += size
        items.append(Item(name, sha, size, target.relative_to(workspace).as_posix()))
        bound: dict[str, Any] = {**{k: entry[k] for k in BOUND}, "sha256": sha, "text": False}
        ext = name.rsplit(".", 1)[1]
        if size != entry["bytes"] or entry.get("added_sha256") not in (None, sha):
            bound.update(
                unreadable="a file changed since it was attached",
                problem=f"the owner's attached file {n} changed since it was attached: attach it again",
            )
        elif total > limit:
            mb = limit // (1024 * 1024)
            bound.update(
                unreadable=f"past the goal's {mb} MB of attached files",
                problem=f"the owner's attached files hold more than the goal's {mb} MB: remove one",
            )
        elif ext in _TEXT_SUFFIXES:
            bound["text"] = size <= ATTACHMENT_TEXT_MAX
            if not bound["text"]:
                bound["unreadable"] = f"a text file over {ATTACHMENT_TEXT_MAX:,} bytes"
            elif sniff(target.name, target.read_bytes()) != (entry["media_type"], f".{ext}"):  # as the upload checks it
                bound.update(
                    text=False,
                    unreadable="a file changed since it was attached",
                    problem=f"the owner's attached file {n} changed since it was attached: attach it again",
                )
        elif ext == "pdf":
            text, why = _pdf_text(target)
            if text is None:
                bound["unreadable"] = why
            else:  # at most read_file's 400,000 characters
                data = text.encode("utf-8")
                extracted = folder / (target.name + EXTRACTED)
                with create_file(workspace, extracted) as sink:
                    sink.write(data)
                digest = hashlib.sha256(data).hexdigest()
                items.append(Item(name + EXTRACTED, digest, len(data), extracted.relative_to(workspace).as_posix()))
                bound.update(text=True, extracted={"name": name + EXTRACTED, "sha256": digest})
        else:
            bound["unreadable"] = "an image"
        manifest.append(bound)
    return items, manifest


def _pdf_text(copy: Path) -> tuple[str | None, str]:
    """The text of a frozen PDF, read page by page with read_file's limits, or None and what kind of PDF it is when a
    role could not read all of it: one with a page that has no text and is not blank (a scan, a drawing: its
    requirements would be missing from the text), one with no text, one longer than read_file reads, or one that is
    not a readable PDF. A page is blank only when it draws nothing and has no image."""
    from nous.api import builtin_tools as tools  # here: read_file's own limits and its bound on PDF reads
    from nous.api.attachment_store import MIN_PDF_TEXT_CHARS

    try:
        from pypdf import PdfReader

        with tools._PDF_READS:
            pages = PdfReader(copy).pages
            if len(pages) > tools._READ_FILE_PDF_MAX_PAGES:
                return None, f"a PDF longer than the {tools._READ_FILE_PDF_MAX_PAGES} pages that are read"
            texts = []
            for n, page in enumerate(pages, 1):
                text = page.extract_text() or ""
                if not text.strip() and not _blank(page):
                    return None, f"a PDF; page {n} has no text"
                texts.append(text)
    except Exception:  # pypdf raises many kinds: damaged, encrypted, unsupported
        return None, "a PDF that cannot be read"
    text = "\n".join(texts).strip()
    if len(text) < MIN_PDF_TEXT_CHARS:
        return None, "a PDF with no text"
    if len(text) > tools._READ_FILE_PDF_MAX_CHARS:
        return None, f"a PDF with more than the {tools._READ_FILE_PDF_MAX_CHARS:,} characters that are read"
    return text, ""


def _blank(page: Any) -> bool:
    """Whether a PDF page draws nothing: no content, or only white space, no annotation (a note shows its own text),
    and no image among its resources."""
    contents = page.get_contents()
    if contents is not None and contents.get_data().strip():
        return False
    if "/Annots" in page:
        try:
            annots = page["/Annots"]
        except Exception:  # a reference that does not resolve: it may show anything
            return False
        if not isinstance(annots, list) or annots:
            return False
    images = (page.get("/Resources") or {}).get("/XObject") or {}
    return not any(images[k].get_object().get("/Subtype") == "/Image" for k in images)


def attachments_changed(
    workspace_dir: str, manifest: Sequence[Mapping[str, Any]], copies: Mapping[str, str]
) -> str | None:
    """Whether an attached file a review froze (``manifest``) changed since: its copy (``copies``: frozen name ->
    snapshot path) is missing or not those bytes, or the owner's file is not. Blocking. A file is said by its place,
    never by its name."""
    workspace = Path(workspace_dir).resolve()
    try:
        for n, entry in enumerate(manifest, 1):
            which, cap = f"the owner's attached file {n}", entry["bytes"]
            snapshot = copies.get(attachment_name(entry))
            if (
                snapshot is None
                or _hash_file(workspace, snapshot, f"the copy of {which}", None, cap)[0] != entry["sha256"]
            ):
                return f"the copy of {which} changed"
            if extracted := entry.get("extracted"):  # a PDF's text, frozen beside its copy
                text, its = copies.get(extracted["name"]), f"the text of {which}"
                if text is None or _hash_file(workspace, text, its)[0] != extracted["sha256"]:
                    return f"{its} changed"
            if _hash_file(workspace, str(entry["path"]), which, None, cap)[0] != entry["sha256"]:
                return f"{which} changed"
    except NotReady as gone:
        return str(gone)
    return None


def _plain_dir(workspace: Path, parts: Sequence[str], *, make: bool) -> Path | None:
    """The folder ``parts`` below ``workspace``, each part a real folder and never a link (made, private, when
    ``make``). None when it is missing and not made. Raises NotReady for a link or a file on the way, or, where the
    platform has owners, for a folder not this process's own or that others may write in. Each part is made and
    opened from its parent's handle, never followed through a link, and checked as opened (``fstat``); what is
    written or removed in it later goes through ``_beneath`` again.
    shortcut: by path where the platform has no dir_fd (Windows), so a swap there is not caught."""
    from nous.api.builtin_tools import _DIR_FD

    at = workspace
    fd = os.open(workspace, _DIR_OPEN) if _DIR_FD else None
    try:
        for part in parts:
            at = at / part
            if make:
                try:
                    os.mkdir(part if fd is not None else at, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                if fd is None:
                    info = os.lstat(at)
                else:
                    opened = os.open(part, _DIR_OPEN, dir_fd=fd)
                    os.close(fd)
                    fd = opened
                    info = os.fstat(fd)
            except FileNotFoundError:
                return None
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise NotReady("the review's own folder is a link or not a folder") from None
                raise
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise NotReady("the review's own folder is a link or not a folder")
            if hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o022):
                raise NotReady("the review's own folder is not private")
    finally:
        if fd is not None:
            os.close(fd)
    return at


@contextmanager
def _beneath(workspace: Path, target: Path) -> Iterator[tuple[int | None, str]]:
    """(folder handle, name) of ``target``, its folder reached from ``workspace`` without following a link, so a
    folder swapped for a link after ``_plain_dir`` looked at it fails closed. Raises NotReady.
    shortcut: by path where the platform has no dir_fd (Windows), so a swap there is not caught; the root is hidden,
    which every restricted write refuses."""
    from nous.api.builtin_tools import PreconditionFailed, _parent_dir, _ParentMissing

    try:
        with _parent_dir(target, workspace) as opened:
            yield opened
    except (PreconditionFailed, _ParentMissing):
        raise NotReady("the review's own folder is a link or not a folder") from None


def create_file(workspace: Path, target: Path) -> BinaryIO:
    """``target`` made new and opened for writing through its folder's handle (``_beneath``): never through a link,
    never over a name that is there already. Raises NotReady for a link on the way."""
    with _beneath(workspace, target) as (folder_fd, leaf):
        fd = os.open(leaf, _CREATE, 0o600, dir_fd=folder_fd)
    return os.fdopen(fd, "wb")


def remove_folder(workspace: Path, target: Path) -> None:
    """The folder ``target`` removed through its parent's handle (``_beneath``): a link on the way stops it, and a
    link in it is removed, never what it names. Never raises for a link or a missing folder."""
    try:
        with _beneath(workspace, target) as (folder_fd, leaf):
            shutil.rmtree(leaf, ignore_errors=True, dir_fd=folder_fd)
    except NotReady:
        return


def freeze(
    workspace_dir: str, outputs: Sequence[str], made_by: set[tuple[str, str]], goal_id: uuid.UUID, review_id: uuid.UUID
) -> list[Item]:
    """Copy each file ``outputs`` name into the review's own folder, hashing the bytes copied: the reviewer reads the
    copy, so a file changed during the review does not change what it reads. Blocking: run it in a thread, outside
    every lock. Raises NotReady."""
    workspace = Path(workspace_dir).resolve()
    items, total = [], 0
    try:
        names = _listed(workspace, outputs, made_by)
        base_parts = snapshot_dir(goal_id, review_id).split("/")
        for n, name in enumerate(names, 1):
            parts = name.split("/")
            folder = _plain_dir(workspace, [*base_parts, *parts[:-1]], make=True)
            assert folder is not None
            target = folder / parts[-1]
            with create_file(workspace, target) as sink:
                sha, size = _hash_file(workspace, name, f"file {n} of the outputs", sink)
            total += size
            if total > BYTES_MAX:
                raise NotReady(f"the outputs hold more than {BYTES_MAX // (1024 * 1024)} MB: name fewer")
            items.append(Item(name, sha, size, target.relative_to(workspace).as_posix()))
    except BaseException:
        drop_snapshot(workspace_dir, goal_id, review_id)
        raise
    return items


def drop_snapshot(workspace_dir: str, goal_id: uuid.UUID, review_id: uuid.UUID) -> None:
    """Remove a review's copies; never through a link on the way to them."""
    try:
        base = _plain_dir(Path(workspace_dir).resolve(), snapshot_dir(goal_id, review_id).split("/"), make=False)
    except NotReady:
        return
    if base is not None:
        remove_folder(Path(workspace_dir).resolve(), base)


def files_changed(
    workspace_dir: str,
    outputs: Sequence[str],
    made_by: set[tuple[str, str]],
    items: Mapping[str, str],
    copies: Mapping[str, str] | None = None,
    sources: Sequence[tuple[str, str, str]] = (),
) -> str | None:
    """Whether the files ``outputs`` name now differ from ``items`` (name -> sha256): one changed, added or removed;
    or a frozen copy (``copies``: name -> snapshot path) no longer has those bytes; or a copy of the harness's evidence
    (``sources``: name, snapshot path, sha256), which no output names, changed or went away. Blocking: run it in a
    thread. A file is said by its place in the frozen list (sorted by name, as a role is shown it), never by its name:
    the reason reaches the journal and the lead, and a name may hold a secret."""
    workspace = Path(workspace_dir).resolve()
    place = {name: n for n, name in enumerate(sorted(items), 1)}
    try:
        for name, snapshot in (copies or {}).items():
            which = f"the copy of frozen file {place.get(name, 0)}"
            if _hash_file(workspace, snapshot, which)[0] != items.get(name):
                return f"{which} changed"
        for n, (_name, snapshot, sha) in enumerate(sorted(sources), 1):
            which = f"the frozen check of commit range {n}"
            if _hash_file(workspace, snapshot, which)[0] != sha:
                return f"{which} changed"
        names = _listed(workspace, outputs, made_by)
        if set(names) != set(items):
            return "the named outputs gained or lost a file"
        for name in names:
            which = f"frozen file {place[name]}"
            if _hash_file(workspace, name, which)[0] != items[name]:
                return f"{which} changed"
    except NotReady as gone:
        return str(gone)
    return None


def candidate_digest(
    items: Sequence[Item],
    summary: str,
    commits: list[dict[str, str]],
    criteria: str,
    outputs: Sequence[str],
    attachments: Sequence[Mapping[str, Any]] = (),
) -> str:
    """The candidate's identity: its files' hashes, the summary, the commits, the intent and what was selected, and
    the owner's attached files (``freeze_attachments``' manifest) when the goal has any: a candidate with none has
    the identity it had before they were bound."""
    from nous.goals import review  # it imports the goal store

    rows = [{"role": "deliverable", "name": i.name, "sha256": i.sha256} for i in items]
    selected: dict[str, Any] = {"summary": summary, "commits": commits, "outputs": locators(outputs)}
    if attachments:
        selected["attachments"] = list(attachments)
    return review.candidate_digest(rows, selected, [], criteria)


def item_rows(
    agent_id: str, review_id: uuid.UUID, items: Sequence[Item], attachments: Sequence[Mapping[str, Any]] = ()
) -> list[GoalReviewItem]:
    """The rows of the frozen files: an output (``deliverable``), or a copy of an attached file in ``attachments``
    (``attachment``, its original path the owner's file)."""
    originals = {attachment_name(a): str(a["path"]) for a in attachments}
    originals |= {a["extracted"]["name"]: str(a["path"]) for a in attachments if a.get("extracted")}  # a PDF's text
    return [
        GoalReviewItem(
            agent_id=agent_id,
            review_id=review_id,
            name=i.name,
            role="attachment" if i.name in originals else "deliverable",
            original_path=originals.get(i.name, i.name),
            snapshot_path=i.snapshot_path,
            sha256=i.sha256,
            size=i.size,
        )
        for i in items
    ]


INFRA_HOLDS = ("reviewer_unavailable", "no_capacity")  # holds of the review's own means, not of the work


async def failures(s: AsyncSession, cycle: GoalReviewCycle) -> int:
    """The failed quality reviews of ``cycle``, across its candidates: an edit never resets them. A cycle that Restart
    fixing opened after a hold of the review's own means carries the failures of the cycle it replaced (and so on
    back), so an outage grants no fresh round; a restart after a quality hold starts from none."""
    earlier = (
        await s.execute(
            select(GoalReviewCycle.n, GoalReviewCycle.state, GoalReviewCycle.hold_reason)
            .where(
                GoalReviewCycle.agent_id == cycle.agent_id,
                GoalReviewCycle.goal_id == cycle.goal_id,
                GoalReviewCycle.n < cycle.n,
            )
            .order_by(GoalReviewCycle.n.desc())
        )
    ).all()
    counted = [cycle.n]
    for n, state, reason in earlier:
        if n != counted[-1] - 1 or state != "superseded" or reason not in INFRA_HOLDS:
            break
        counted.append(n)
    return int(
        await s.scalar(
            select(func.count()).where(
                GoalReview.agent_id == cycle.agent_id,
                GoalReview.goal_id == cycle.goal_id,
                GoalReview.cycle_n.in_(counted),
                GoalReview.state == "findings",
            )
        )
        or 0
    )


async def latest_review(s: AsyncSession, cycle: GoalReviewCycle) -> GoalReview | None:
    return await s.scalar(
        select(GoalReview)
        .where(
            GoalReview.agent_id == cycle.agent_id,
            GoalReview.goal_id == cycle.goal_id,
            GoalReview.cycle_n == cycle.n,
        )
        .order_by(GoalReview.generation.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )


async def stale_reason(
    s: AsyncSession, settings: Any, review: GoalReview, goal: Goal, cycle: GoalReviewCycle | None, *, rev: bool = True
) -> str | None:
    """Why ``review``'s frozen candidate is no longer the goal's work, or None: the cycle moved on, a task was given
    out after the freeze (``rev``), a task of the work ran again or ended otherwise, the goal's words changed, a named
    output changed, appeared or went away, a frozen copy changed, or the goal's attached files changed (one added,
    removed or edited, or its copy). The one freshness check of a verdict, a claim,
    a delivery and both finishes. Reads the files: keep the locks it runs under short."""
    if cycle is None or not cycle.current or cycle.n != review.cycle_n:
        return "the review cycle moved on"
    if rev and cycle.rev != review.rev:
        return "the team's work changed after it was frozen"
    if intent_hash(goal) != review.criteria_rev:
        return "the goal's words changed after the work was frozen"
    tasks = await cycle_tasks(s, cycle)
    frozen = {tuple(key) for key in review.request.get("work_keys", [])}
    if work_hash([(n, v) for n, v in tasks if (n, v.task.n) in frozen]) != review.request.get("work"):
        return "a task of the work ran again or ended otherwise after it was frozen"
    rows = await s.execute(
        select(GoalReviewItem.name, GoalReviewItem.sha256, GoalReviewItem.snapshot_path, GoalReviewItem.role).where(
            GoalReviewItem.agent_id == review.agent_id, GoalReviewItem.review_id == review.id
        )
    )
    found = rows.all()
    named = [(name, sha, snapshot) for name, sha, snapshot, role in found if role == "deliverable"]  # the outputs
    sources = [(name, snapshot, sha) for name, sha, snapshot, role in found if role == "source"]  # the commits' check
    items = {name: sha for name, sha, _ in named}
    copies = {name: snapshot for name, _, snapshot in named}
    outputs = review.request.get("outputs", [])
    manifest = review.request.get("attachments")  # None: frozen before the owner's files were bound, no such check
    if manifest is not None:
        try:
            current = [{k: a[k] for k in BOUND} for a in attachment_list(goal)]
            if current != [{k: a[k] for k in BOUND} for a in manifest]:
                return "the goal's files changed after the work was frozen"
        except NotReady as bad:
            return str(bad)
    if why := await asyncio.to_thread(
        files_changed, settings.workspace_dir, outputs, producers(tasks), items, copies, sources
    ):
        return why
    if not manifest:
        return None
    attached = {name: snapshot for name, _, snapshot, role in found if role == "attachment"}
    return await asyncio.to_thread(attachments_changed, settings.workspace_dir, manifest, attached)


# ---- the finish gate -----------------------------------------------------------------------------------------------

REVIEW_REF = "review:"  # a done claim's evidence: the review whose PASS it was made under
NOT_REVIEWED = "the team's work has not passed its review: call ready_for_review with the finished work first"


UNREVIEWED_WORK = (
    "work was given out while the owner's review was off and has not been reviewed: call ready_for_review with the "
    "finished work"
)


async def unbound_work(s: AsyncSession, settings: Any, goal: Goal, day: date | None) -> bool:
    """Whether a build task of the goal's work (of ``day``'s sessions for a goal that runs every day) belongs to no
    review cycle: given out while the review was off. The next ``ensure_cycle`` takes it in, which needs a new
    review."""
    sessions = select(GoalSession.id).where(GoalSession.agent_id == goal.agent_id, GoalSession.goal_id == goal.id)
    if day is not None:
        sessions = sessions.where(session_day(settings) == day)
    found = await s.scalar(
        select(TeamTask.id)
        .where(
            TeamTask.agent_id == goal.agent_id,
            TeamTask.goal_id == goal.id,
            TeamTask.session_id.in_(sessions),
            TeamTask.cycle_n.is_(None),
            TeamTask.purpose == "build",
        )
        .limit(1)
    )
    return found is not None


async def current_pass(
    s: AsyncSession, settings: Any, goal: Goal, row: GoalSession | None
) -> tuple[GoalReview | None, str | None]:
    """The PASS a team goal's work has now, or why it has none: the current cycle is open and is the work's (for a
    daily goal, of the session's day, which is also today's scheduling day: yesterday's verdict is no PASS after
    midnight, whatever session is still open), no build task of the work is outside every cycle (``unbound_work``),
    its latest review passed, and that candidate is still the work (``stale_reason``). Under the session's and the
    goal's locks; the cycle's is taken here. Reads only: no cycle is made. The one rule of a done claim, both
    automatic finishes and a delivery task."""
    cycle = await current_cycle(s, goal.agent_id, goal.id)
    now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
    day = applicable_day(settings, goal, row, now)
    if cycle is None or cycle.sched_date != day:
        return None, NOT_REVIEWED
    if day is not None and day != pacing.session_day(settings, now):
        return None, "the day of this work is over; its review does not count for another day"
    if cycle.state == "held":
        return None, HELD_FOR_OWNER + " Do not claim done."
    if cycle.state != "open":  # cleared (the day was confirmed) or closed: no PASS for more work
        return None, NOT_REVIEWED
    if await unbound_work(s, settings, goal, day):
        return None, UNREVIEWED_WORK
    latest = await latest_review(s, cycle)
    if latest is None or latest.state != "pass":
        return None, NOT_REVIEWED
    if (why := await stale_reason(s, settings, latest, goal, cycle)) is not None:
        return None, f"the work that passed its review changed ({why}): call ready_for_review again"
    return latest, None


async def finish_problem(
    s: AsyncSession, settings: Any, goal: Goal, row: GoalSession | None, *, claim_seq: int | None = None
) -> str | None:
    """Why the harness may not finish a team goal (or close its day) now, or None: with the review on, its work has
    a current PASS (``current_pass``) and the goal's latest done claim was made under that PASS (its evidence names
    the review). ``claim_seq``: the claim a check confirmed, which must be that latest claim. Off, or a solo goal:
    None, today's rule. Under the session's and the goal's locks."""
    if not goal.team or not enabled(settings):
        return None
    latest, why = await current_pass(s, settings, goal, row)
    if latest is None:
        return why
    claim = (
        await s.execute(
            select(GoalJournal.seq, GoalJournal.evidence)
            .where(
                GoalJournal.agent_id == goal.agent_id,
                GoalJournal.goal_id == goal.id,
                GoalJournal.kind == "done_claim",
            )
            .order_by(GoalJournal.seq.desc())
            .limit(1)
        )
    ).first()
    if claim is None or f"{REVIEW_REF}{latest.id}" not in (claim.evidence or []):
        return "the lead has not claimed done since the review passed"
    if claim_seq is not None and claim.seq != claim_seq:
        return "a newer done claim was made after the one the check confirmed"
    return None


# ---- a goal that runs every day ------------------------------------------------------------------------------------


async def fixing_today(s: AsyncSession, settings: Any, goal: Goal, day: date | None) -> bool:
    """Whether a team's work of ``day`` still goes on: the owner's review is on and the goal's cycle of that day is
    open with no current PASS (``current_pass``, the finish gate's own rule: a PASS whose work changed or grew since
    is none). Its sessions then carry across the day; a held cycle waits for the owner. Reads only (the cycle is
    locked by ``current_pass``)."""
    if not goal.team or goal.daily_at_minute is None or day is None or not enabled(settings):
        return False
    cycle = await s.scalar(
        select(GoalReviewCycle).where(
            GoalReviewCycle.agent_id == goal.agent_id,
            GoalReviewCycle.goal_id == goal.id,
            GoalReviewCycle.current.is_(True),
            GoalReviewCycle.sched_date == day,
        )
    )
    if cycle is None or cycle.state != "open":
        return False
    passed, _ = await current_pass(s, settings, goal, None)  # today's day, as the driver schedules
    return passed is None


async def day_cycle(s: AsyncSession, agent_id: str, goal_id: uuid.UUID, day: date) -> GoalReviewCycle | None:
    """The goal's cycle of ``day``, locked."""
    return await s.scalar(
        select(GoalReviewCycle)
        .where(
            GoalReviewCycle.agent_id == agent_id,
            GoalReviewCycle.goal_id == goal_id,
            GoalReviewCycle.sched_date == day,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def clear_day(s: AsyncSession, goal: Goal, day: date, now: datetime) -> None:
    """``day`` of a goal that runs every day was confirmed (by the owner, or by its verified delivery after a claim
    under a PASS): its open or held cycle is ``cleared``, so midnight does not record it as unconfirmed. Only that
    day's cycle: a late confirm of an earlier day never clears today's. Under the goal's lock; the cycle's is taken
    here."""
    cycle = await current_cycle(s, goal.agent_id, goal.id)
    if cycle is not None and cycle.sched_date == day and cycle.state in ("open", "held"):
        cycle.state = "cleared"
        cycle.version += 1
        cycle.updated_at = now
        await stale_live(s, cycle)
