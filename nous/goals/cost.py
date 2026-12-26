"""What a goal's model calls cost, by role, written by the harness when the goal ends (G-0030/G-0031: review cost was
estimated by hand from the call log).

Read from ``nous_system.model_call_log`` (it has rows only while ``NOUS_MODEL_CALL_LOG_ENABLED`` is on). Each row is
counted once, in the first role it matches:

- reviewer, critic: a run of a review team task (``purpose`` review, member ``reviewer`` or ``critic``);
- builders: a run of any other team task of the goal (build or delivery);
- coordinator: a decision turn of one of the goal's sessions (its session id ``intent-<root>``);
- other: any other subtask or DAG under one of the goal's session roots.

A run belongs to a team task by the stamp its metadata carries (``team_task.build_stamp``), so a run of a task that
was later run again still counts as that task's. Dollars are estimates from the owner's price list
(``NOUS_GOAL_COST_PRICES``, per million tokens); a model it does not list shows its tokens with "price unknown", and
nothing is guessed. Not counted: calls made while the log was off or swept by its retention, calls of no session or
run of the goal (embeddings, reranks, sleep, the heartbeat, jobs launched from the chain), and calls that failed
before they returned their usage. This changes no token budget: cache reads are shown here, never charged.

The summary is written to ``goals/<goal id>/COST.md`` in the workspace: beside the goal's own files, outside every
candidate a review freezes (a candidate holds its named outputs and the attached files the goal lists), so writing
it never makes a review stale. A failure to write it is logged and never fails or holds the goal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Text, and_, case, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nous import team_task
from nous.brain import continuation, intentions
from nous.storage.models import Goal, GoalSession, Intention, ModelCallLog, Subtask, TeamTask

logger = logging.getLogger(__name__)

ROLES = ("coordinator", "builders", "reviewer", "critic", "other")
PRICE_KEYS = ("input", "cache_write", "cache_read", "output")  # dollars per million tokens, each
FILE_NAME = "COST.md"
ENDED = ("done", "failed", "cancelled")
WINDOW = timedelta(hours=2)  # a goal that ended longer ago than this is not written again
SETTLE = timedelta(minutes=10)  # written again each tick until this long after the end: late rows come in
_warned: set[uuid.UUID] = set()  # goals whose summary failed: warned once per process


@dataclass(frozen=True)
class Line:
    """One role's calls of one model, summed."""

    role: str
    model: str
    calls: int
    uncached: int
    cache_write: int | None
    cache_read: int | None
    output: int
    missing_usage: bool = False


async def goal_lines(s: AsyncSession, agent_id: str, goal_id: uuid.UUID) -> list[Line]:
    """The goal's model calls by role and model (the module's rules), each row of the log counted once."""
    roots = select(GoalSession.root_id).where(
        GoalSession.agent_id == agent_id, GoalSession.goal_id == goal_id, GoalSession.root_id.is_not(None)
    )
    turn_sessions = select(func.concat(continuation.INTENT_SESSION_PREFIX, cast(GoalSession.root_id, Text))).where(
        GoalSession.agent_id == agent_id, GoalSession.goal_id == goal_id, GoalSession.root_id.is_not(None)
    )

    def lineage(kind: str):
        return select(Intention.source_id).where(
            Intention.agent_id == agent_id, Intention.root_id.in_(roots), Intention.source_kind == kind
        )

    stamped = Subtask.metadata_[team_task.STAMP_KEY]["task_id"].astext
    task = (
        select(Subtask.id.label("run_id"), TeamTask.purpose, TeamTask.member)
        .join(TeamTask, cast(TeamTask.id, Text) == stamped)
        .where(TeamTask.agent_id == agent_id, TeamTask.goal_id == goal_id)
        .subquery()
    )
    review = task.c.purpose == "review"
    role = case(
        (and_(review, task.c.member == "reviewer"), literal("reviewer")),
        (and_(review, task.c.member == "critic"), literal("critic")),
        (task.c.run_id.is_not(None), literal("builders")),
        (ModelCallLog.session_id.in_(turn_sessions), literal("coordinator")),
        else_=literal("other"),
    ).label("role")
    model = func.coalesce(ModelCallLog.model, "unknown model").label("model")

    def total(column: Any) -> Any:
        return func.coalesce(func.sum(column), 0)

    rows = await s.execute(
        select(
            role,
            model,
            total(ModelCallLog.call_count),
            total(ModelCallLog.input_uncached),
            func.sum(ModelCallLog.cache_write),
            func.sum(ModelCallLog.cache_read),
            total(ModelCallLog.output_tokens),
            func.count().filter(
                ModelCallLog.model.contains("/"),
                or_(ModelCallLog.usage_estimated, ModelCallLog.input_uncached.is_(None), ModelCallLog.output_tokens.is_(None)),
            ),
        )
        .outerjoin(task, task.c.run_id == ModelCallLog.subtask_id)
        .where(
            ModelCallLog.agent_id == agent_id,
            or_(
                task.c.run_id.is_not(None),
                ModelCallLog.session_id.in_(turn_sessions),
                cast(ModelCallLog.subtask_id, Text).in_(lineage(intentions.SOURCE_SUBTASK)),
                cast(ModelCallLog.dag_id, Text).in_(lineage(intentions.SOURCE_DAG)),
            ),
        )
        .group_by(role, model)
    )
    return [
        Line(str(r), str(m), *(int(x) if x is not None else None for x in rest[:-1]), bool(rest[-1]))
        for r, m, *rest in rows
    ]


def prices(settings: Any) -> dict[str, dict[str, float]]:
    """The owner's price list (``goal_cost_prices``, JSON text), only the entries that give all four prices as numbers
    of 0 or more: any other entry, or a text that is not a JSON object, is a model with no known price."""
    raw = getattr(settings, "goal_cost_prices", "") or ""
    try:
        listed = json.loads(raw) if isinstance(raw, str) and raw.strip() else raw
    except ValueError:
        listed = None
    out = {}
    for model, entry in (listed if isinstance(listed, Mapping) else {}).items():
        if isinstance(entry, Mapping) and all(
            isinstance(entry.get(k), int | float) and not isinstance(entry.get(k), bool) and entry[k] >= 0
            for k in PRICE_KEYS
        ):
            out[str(model)] = {k: float(entry[k]) for k in PRICE_KEYS}
    directory = getattr(settings, "_model_providers", None)
    if directory is not None:
        for model in directory.profile.models:
            if directory.profile.server(model.server).free:
                out[model.id] = dict.fromkeys(PRICE_KEYS, 0.0)
            elif model.input_price is not None and model.output_price is not None:
                out[model.id] = dict(input=model.input_price, output=model.output_price,
                                     cache_write=model.input_price, cache_read=model.input_price)
    return out


def dollars(line: Line, price: Mapping[str, float] | None) -> float | None:
    """The estimated dollars of ``line`` at ``price`` per million tokens; None with no price."""
    if price is None or (line.missing_usage and any(price.values())):
        return None
    tokens = (line.uncached, line.cache_write or 0, line.cache_read or 0, line.output)
    return sum(n * price[k] for n, k in zip(tokens, PRICE_KEYS, strict=True)) / 1_000_000


def render(goal: Goal, lines: Sequence[Line], price_list: Mapping[str, Mapping[str, float]], now: datetime) -> str:
    """The summary as markdown: a table by role, then by role and model, then what it leaves out."""
    head = (
        f"# Cost of goal {goal.short_id or goal.id}\n\n"
        f"Written by the harness at {now:%Y-%m-%d %H:%M} UTC from the model-call log; not part of any reviewed work. "
        "Dollars are estimates at the owner's price list (per million tokens); a model it does not list says "
        '"price unknown".\n'
    )
    columns = (
        "| Role | Calls | Uncached input | Cache writes | Cache reads | Output | Estimated $ |\n"
        "|---|---:|---:|---:|---:|---:|---:|"
    )

    def row(label: str, group: Sequence[Line]) -> str:
        sums = []
        for key in ("calls", "uncached", "cache_write", "cache_read", "output"):
            counts = [getattr(line, key) for line in group if getattr(line, key) is not None]
            sums.append(f"{sum(counts):,}" if counts or not group else "Not reported")
        known = [dollars(line, price_list.get(line.model)) for line in group]
        if not group:
            cost = "0.00"
        elif all(d is None for d in known):
            cost = "price unknown"
        else:
            cost = f"{sum(d for d in known if d is not None):,.2f}"
            if any(d is None for d in known):
                cost += " + price unknown"
        return f"| {label} | " + " | ".join(sums) + f" | {cost} |"

    by_role = [row(r, [line for line in lines if line.role == r]) for r in ROLES]
    by_role.append(row("**all**", lines))
    detail = [
        row(f"{line.role}, {line.model}", [line])
        for line in sorted(lines, key=lambda line: (ROLES.index(line.role), line.model))
    ]
    left_out = (
        "\nNot included: calls made while the model-call log was off or already swept by its retention, calls of no "
        "session or run of this goal (embeddings, reranks, sleep, the heartbeat, jobs launched from the chain), and "
        "calls that failed before they returned their usage. Builders are the team tasks that are not reviews "
        "(delivery tasks too); other is any other subtask or DAG of the goal's sessions. Cache reads are shown, "
        "not counted against any token budget.\n"
    )
    return "\n".join([head, "## By role\n", columns, *by_role, "\n## By role and model\n", columns, *detail, left_out])


def cost_path(workspace_dir: str, goal_id: uuid.UUID) -> Path:
    return Path(workspace_dir) / "goals" / str(goal_id) / FILE_NAME


def write_file(path: Path, text: str) -> None:
    """``text`` to ``path`` in one step (a temporary file beside it, then a rename), never through a link."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()
    fd, tmp = tempfile.mkstemp(prefix=".cost-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as sink:
            sink.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


async def write_cost(db: Any, settings: Any, goal_id: uuid.UUID) -> bool:
    """Write the goal's summary (``render``) to ``cost_path``. Returns whether it was written; never raises."""
    try:
        async with db.session() as s:
            goal = await s.get(Goal, goal_id)
            if goal is None or goal.agent_id != settings.agent_id:
                return False
            lines = await goal_lines(s, settings.agent_id, goal_id)
            now = (await s.execute(select(func.now()))).scalar_one()
        text = render(goal, lines, prices(settings), now)
        await asyncio.to_thread(write_file, cost_path(settings.workspace_dir, goal_id), text)
        return True
    except Exception:
        if goal_id not in _warned:  # tried again each tick within WINDOW: said once
            _warned.add(goal_id)
            logger.warning("The cost summary of goal %s was not written", goal_id, exc_info=True)
        return False


async def write_ended(db: Any, settings: Any) -> int:
    """The driver's, each tick: the summary of each goal that ended within ``WINDOW``, written while it is missing or
    older than ``SETTLE`` after the end (so the last calls of the end are in it). Returns how many were written;
    never raises."""
    try:
        async with db.session() as s:
            now = (await s.execute(select(func.now()))).scalar_one()
            ended = (
                await s.execute(
                    select(Goal.id, Goal.finished_at).where(
                        Goal.agent_id == settings.agent_id,
                        Goal.state.in_(ENDED),
                        Goal.finished_at >= now - WINDOW,
                    )
                )
            ).all()
    except Exception:
        logger.warning("The goals that ended could not be read for their cost summaries", exc_info=True)
        return 0
    written = 0
    for goal_id, finished_at in ended:
        path = cost_path(settings.workspace_dir, goal_id)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime is not None and mtime >= (finished_at + SETTLE).timestamp():
            continue
        written += await write_cost(db, settings, goal_id)
    return written
