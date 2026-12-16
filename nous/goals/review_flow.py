"""The team review as a step before done (codex-tasks/TEAM-REVIEW-FLOW-BUILD-2026-12-16.md, decision 65de7f90).

The lead of a team goal declares the finished work ready (``ready_for_review``). The harness freezes it: the goal's
intent, the lead's summary, a hashed copy of every named output and the commits it names. A reviewer and a critic then
review that frozen candidate. Findings go back to the team, and the lead declares the fixed work ready again. A done
claim needs a current PASS. Sends are not gated, and solo goals are unchanged.

The cycle helpers run in the caller's transaction with the session and goal rows already locked (the goals code's
order: session, then goal, then cycle). Nothing here commits. The switch and the model are read live, never cached.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nous import team_task
from nous.goals import pacing, review_contract
from nous.goals.team_work import BLOCKED, DONE, DROPPED, WAITING, TaskView
from nous.storage.models import Goal, GoalReview, GoalReviewCycle, GoalReviewItem, GoalSession, Subtask, TeamTask

LIVE = ("queued", "frozen", "running")
REVIEWS_DIR = "reviews"  # workspace/reviews/<goal>/<review>/: the frozen copies, outside every folder a turn writes in
OUTPUTS_MAX = 40  # locators one call may name
FILES_MAX = 200  # files of a candidate, folders expanded
BYTES_MAX = 64 * 1024 * 1024  # bytes of a candidate, all files together
COMMITS_MAX = 5
_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
EXCLUDED_WHY = "the owner's designated delivery: it is judged by its receipt, not by the review"


def enabled(settings: Any) -> bool:
    """The owner's switch, read now. shortcut: getattr until review-c's ``goal_review_enabled`` setting is merged."""
    return bool(getattr(settings, review_contract.ENABLED_SETTING, review_contract.ENABLED_DEFAULT))


# ---- cycles ------------------------------------------------------------------------------------------------------


def applicable_day(settings: Any, goal: Goal, row: GoalSession | None, now: datetime) -> date | None:
    """The day a goal's work belongs to: None for a one-off goal; for a daily goal the open session's stored day, else
    today's (``pacing.session_day``)."""
    if goal.daily_at_minute is None:
        return None
    if row is not None and row.sched_date is not None:
        return row.sched_date
    return pacing.session_day(settings, now)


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
    s: AsyncSession, settings: Any, goal: Goal, row: GoalSession, *, opened_by: str, now: datetime
) -> GoalReviewCycle | None:
    """The applicable cycle of ``goal`` (session and goal locked by the caller), locked, created when it has none:
    cycle 1 of a one-off goal, or the cycle of the session's day for a daily goal. A day that has a cycle is never
    reopened: that cycle is returned whatever its state. None for a day before the current cycle's day. The session's
    build tasks no cycle holds yet (given out while the review was off, or before it existed) join the cycle."""
    agent_id = goal.agent_id
    day = applicable_day(settings, goal, row, now)
    cur = await current_cycle(s, agent_id, goal.id)
    cycle = cur if cur is not None and cur.sched_date == day else None
    if cycle is None and day is not None:
        cycle = await s.scalar(
            select(GoalReviewCycle)
            .where(
                GoalReviewCycle.agent_id == agent_id,
                GoalReviewCycle.goal_id == goal.id,
                GoalReviewCycle.sched_date == day,
            )
            .with_for_update()
        )
        if cycle is None and cur is not None and cur.sched_date is not None and day < cur.sched_date:
            return None
    if cycle is None:
        if cur is not None:  # the day is over, or the goal changed between one-off and daily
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
        await s.execute(
            update(TeamTask)
            .where(
                TeamTask.agent_id == agent_id,
                TeamTask.session_id == row.id,
                TeamTask.cycle_n.is_(None),
                TeamTask.purpose == "build",
            )
            .values(cycle_n=cycle.n)
            .execution_options(synchronize_session=False)
        )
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


def unready(tasks: Sequence[tuple[int, TaskView]], session_n: int) -> list[str]:
    """Why the cycle's work is not ready for review, one line per task, [] when it is: every task is done, dropped by
    the harness, or redone by a later done task (``continues``). Nothing may be queued, working, waiting, held for a
    check, blocked, failed, cancelled or unfinished."""
    redone = {(n, v.task.continues_n) for n, v in tasks if v.state == DONE and v.task.continues_n is not None}
    problems = []
    for n, view in tasks:
        task = view.task
        if task.not_started == DROPPED or (n, task.n) in redone:
            continue
        name = f"task {task.n}" if n == session_n else f"task {task.n} of session {n}"
        if task.not_started == WAITING:
            problems.append(f"{name} is waiting for the tasks it comes after")
        elif task.not_started == BLOCKED:
            problems.append(f"{name} was never started: a task it came after did not finish")
        elif task.not_started is not None:
            problems.append(f"{name} was not started: the check stopped it")
        elif view.state != DONE:
            problems.append(f"{name} is {view.state}")
    return problems


# ---- the candidate -----------------------------------------------------------------------------------------------


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def intent(goal: Goal) -> dict[str, Any]:
    """What the review judges against, from the owner's own words: the goal's title, objective and done-when verbatim,
    and the one span left out of scope, the step of the owner's designated delivery (only that step: its prerequisites
    are work to review). The lead cannot change it."""
    excluded = []
    rule = goal.delivery_rule
    if rule:
        step = next((p for p in goal.plan or [] if p.get("id") == rule.get("step_id")), None)
        excluded.append({"step_id": rule.get("step_id"), "text": (step or {}).get("text", ""), "why": EXCLUDED_WHY})
    return {"title": goal.title, "objective": goal.objective, "done_when": goal.done_when, "excluded": excluded}


def intent_hash(goal: Goal) -> str:
    return _sha(intent(goal))


class NotReady(ValueError):
    """A candidate the harness will not freeze; the text says why, in words the lead can act on."""


def commits_of(raw: Any, goal: Goal) -> list[dict[str, str]]:
    """The commits a candidate names, each {repo, base, head} with full SHAs, of a repository of the goal. A SHA names
    fixed content, so it is never resolved again; it is the lead's word until the reviewer checks it out."""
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


def _goal_folder(path: str, roots: set[str]) -> tuple[str, ...]:
    """``path`` as its parts, when it is under a task folder of a session of this goal and not in a task's inputs."""
    parts = tuple(p for p in path.split("/") if p)
    if len(parts) < 4 or parts[0] != team_task.ROOTS_DIR or parts[1] not in roots or parts[2] != team_task.TASKS_DIR:
        raise NotReady(f"{path[:200]}: an output must be under intentions/<root>/tasks/ of a session of this goal")
    if parts[3] != team_task.SHARED_DIR and len(parts) > 4 and parts[4].casefold() == team_task.INPUTS_DIR:
        raise NotReady(f"{path[:200]}: a task's inputs/ are what it was given, not what it made")
    for part in parts:
        team_task._check_path_part(part)
    return parts


def _listed(workspace: Path, outputs: Sequence[str], roots: set[str]) -> list[str]:
    """The files ``outputs`` name, folders (ending in /) expanded, hidden names and links left out, in a stable
    order. Raises NotReady for a path outside the goal, a missing file or an empty folder."""
    files: list[str] = []
    for path in outputs:
        parts = _goal_folder(path, roots)
        try:
            target = team_task._unlinked(workspace, parts)
        except team_task.PathRefused as refused:
            raise NotReady(f"{path[:200]}: {refused}") from None
        if not path.endswith("/"):
            if not target.is_file():
                raise NotReady(f"{path[:200]}: there is no such file")
            files.append("/".join(parts))
            continue
        found = []
        for at, folders, names in os.walk(target):  # a link to a folder is not followed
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
            raise NotReady(f"{path[:200]}: the folder has no files")
        files += sorted(found)
    files = list(dict.fromkeys(files))
    if len(files) > FILES_MAX:
        raise NotReady(f"the outputs are {len(files)} files, more than {FILES_MAX}: name fewer")
    return files


def _hash_file(workspace: Path, name: str, sink: Any = None) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    try:
        with team_task._opened_file(workspace, team_task._unlinked(workspace, name.split("/"))) as source:
            while chunk := source.read(256 * 1024):
                size += len(chunk)
                if size > BYTES_MAX:
                    raise NotReady(f"the outputs hold more than {BYTES_MAX // (1024 * 1024)} MB: name fewer")
                digest.update(chunk)
                if sink is not None:
                    sink.write(chunk)
    except team_task.PathRefused as refused:
        raise NotReady(f"{name[:200]}: {refused}") from None
    return digest.hexdigest(), size


@dataclass(frozen=True)
class Item:
    name: str
    sha256: str
    size: int
    snapshot_path: str


def snapshot_dir(goal_id: uuid.UUID, review_id: uuid.UUID) -> str:
    return f"{REVIEWS_DIR}/{goal_id}/{review_id}"


def freeze(
    workspace_dir: str, outputs: Sequence[str], roots: set[str], goal_id: uuid.UUID, review_id: uuid.UUID
) -> list[Item]:
    """Copy each file ``outputs`` name into the review's own folder, hashing the bytes copied: the reviewer reads the
    copy, so a file changed during the review does not change what it reads. Blocking: run it in a thread, outside
    every lock. Raises NotReady."""
    workspace = Path(workspace_dir).resolve()
    base = workspace.joinpath(*snapshot_dir(goal_id, review_id).split("/"))
    items, total = [], 0
    try:
        for name in _listed(workspace, outputs, roots):
            target = base.joinpath(*name.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "xb") as sink:
                sha, size = _hash_file(workspace, name, sink)
            total += size
            if total > BYTES_MAX:
                raise NotReady(f"the outputs hold more than {BYTES_MAX // (1024 * 1024)} MB: name fewer")
            items.append(Item(name, sha, size, target.relative_to(workspace).as_posix()))
    except BaseException:
        drop_snapshot(workspace_dir, goal_id, review_id)
        raise
    return items


def drop_snapshot(workspace_dir: str, goal_id: uuid.UUID, review_id: uuid.UUID) -> None:
    shutil.rmtree(Path(workspace_dir).joinpath(*snapshot_dir(goal_id, review_id).split("/")), ignore_errors=True)


def files_changed(workspace_dir: str, outputs: Sequence[str], roots: set[str], items: Mapping[str, str]) -> str | None:
    """Whether the files ``outputs`` name now differ from ``items`` (name -> sha256): one changed, added or removed.
    Blocking: run it in a thread."""
    workspace = Path(workspace_dir).resolve()
    try:
        names = _listed(workspace, outputs, roots)
        if set(names) != set(items):
            return "the named outputs gained or lost a file"
        for name in names:
            if _hash_file(workspace, name)[0] != items[name]:
                return f"{name[:200]} changed"
    except NotReady as gone:
        return str(gone)
    return None


def candidate_digest(items: Sequence[Item], summary: str, commits: list[dict[str, str]], criteria: str) -> str:
    from nous.goals import review  # it imports the goal store

    rows = [{"role": "deliverable", "name": i.name, "sha256": i.sha256} for i in items]
    return review.candidate_digest(rows, {"summary": summary, "commits": commits}, [], criteria)


async def goal_roots(s: AsyncSession, agent_id: str, goal_id: uuid.UUID) -> set[str]:
    rows = await s.scalars(
        select(GoalSession.root_id).where(
            GoalSession.agent_id == agent_id, GoalSession.goal_id == goal_id, GoalSession.root_id.is_not(None)
        )
    )
    return {str(r) for r in rows}


def item_rows(agent_id: str, review_id: uuid.UUID, items: Sequence[Item]) -> list[GoalReviewItem]:
    return [
        GoalReviewItem(
            agent_id=agent_id,
            review_id=review_id,
            name=i.name,
            role="deliverable",
            original_path=i.name,
            snapshot_path=i.snapshot_path,
            sha256=i.sha256,
            size=i.size,
        )
        for i in items
    ]


async def failures(s: AsyncSession, cycle: GoalReviewCycle) -> int:
    """The failed quality reviews of ``cycle``, across its candidates: an edit never resets them."""
    return int(
        await s.scalar(
            select(func.count()).where(
                GoalReview.agent_id == cycle.agent_id,
                GoalReview.goal_id == cycle.goal_id,
                GoalReview.cycle_n == cycle.n,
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
    out after the freeze (``rev``), the goal's words changed, or a named output changed, appeared or went away. The
    one freshness check of a verdict, a claim and both finishes. Reads the files: keep the locks it runs under short."""
    if cycle is None or not cycle.current or cycle.n != review.cycle_n:
        return "the review cycle moved on"
    if rev and cycle.rev != review.rev:
        return "the team's work changed after it was frozen"
    if intent_hash(goal) != review.criteria_rev:
        return "the goal's words changed after the work was frozen"
    rows = await s.execute(
        select(GoalReviewItem.name, GoalReviewItem.sha256).where(
            GoalReviewItem.agent_id == review.agent_id, GoalReviewItem.review_id == review.id
        )
    )
    items = {name: sha for name, sha in rows}
    roots = await goal_roots(s, review.agent_id, review.goal_id)
    return await asyncio.to_thread(
        files_changed, settings.workspace_dir, review.request.get("outputs", []), roots, items
    )
