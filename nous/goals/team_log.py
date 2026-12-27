"""The log of a team's sessions (``brain.team_messages``): a copy, made after the fact, of what other rows hold.

``lines_of`` reads what a session's rows say was said: its start, the tasks given out, what their runs reported, what
the owner was asked and answered, the owner's notes and the assignments that were refused. ``TeamLog`` writes the ones
the log does not have yet, each session in its own transaction. Each line is named by the row it was made from
(``source_key``), so writing it again adds nothing, and its time is that row's, so a session that ran before the log was
copied reads the same as one copied as it went. The lines of checks are written with the check
(``team_tools``), not here.

Nothing depends on a copy: one that fails is logged and made at the next tick. Every text is redacted, then cut.
``KEEP_DAYS`` after a goal ended its lines' texts and its tasks' long texts are cleared, and nothing is copied for it
any more. The rows stay.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from nous.autonomy.tool_labels import TOOL_LABELS, tool_label
from nous.brain import continuation
from nous.cognitive.ledger_store import redact_output, redact_structure
from nous.config import AUTO_APPROVAL_ACTOR
from nous.goals.team_work import RESTART_ERROR, TaskView, task_files, tasks_of
from nous.heart.result_inbox import subtask_envelope
from nous.resource_link_privacy import diagnostic_copy, remember_resource_links, resource_link_scope
from nous.storage.database import Database
from nous.storage.models import (
    Goal,
    GoalJournal,
    GoalSession,
    Intention,
    IntentionProposal,
    ResultInbox,
    Subtask,
    TeamMessage,
    TeamTask,
    ToolCallLog,
)

logger = logging.getLogger(__name__)

KEEP_DAYS = 90
BODY_MAX = 4000
BATCH = 20  # the ended sessions one tick looks at again, in turn
LIMITS_MAX = 50  # refused assignments of one session that are copied
CLEAR_SECONDS = 3600.0  # between two clearings
CLEARED = f"Removed after {KEEP_DAYS} days."

YOU, COORDINATOR, CHECK, NOUS, FIRST_TASK = "You", "Coordinator", "Check", "Nous", "First task"
_ASSIGN = "task_assign"
# How a run that failed ended, in words; any other way by its error.
_ENDINGS = {
    "timed_out": "Ran out of time, did not finish.",
    "incomplete_no_terminal": "Ended without a report.",
    "validation_failed": "Its report could not be used.",
}
# The tools' names as they can stand in a sentence: the one-word names that are ordinary words too are left out.
_TOOL_NAME = re.compile(
    r"\b(" + "|".join(sorted((n for n in TOOL_LABELS if "_" in n or n == "bash"), key=len, reverse=True)) + r")\b"
)


@dataclass(frozen=True)
class Line:
    """One line of the log."""

    key: str
    at: datetime
    kind: str
    sender: str
    recipient: str
    body: str
    task: TeamTask | None = None


# ---- what a session's rows say --------------------------------------------------------------------------------------


def _goal_line(goal: Goal, row: GoalSession) -> Line:
    body = f"Session {row.n}. {goal.title}\nDone when: {goal.done_when}"
    return Line(f"goal:{row.id}", row.started_at, "goal", YOU, COORDINATOR, body)


def task_lines(task: TeamTask) -> list[Line]:
    """One line for each round of a task: the texts of the earlier rounds, which were not started, then the ones it
    holds now. A round that was not started went to the check, not to the member."""
    redoes = "" if task.continues_n is None else f", redoing task {task.continues_n}"
    lines = []
    for number, texts in enumerate(task.rounds, start=1):
        body = f"Task {task.n}{redoes}: {texts['title']}\n{texts['brief']}\nDone when: {texts['done_when']}"
        at = datetime.fromisoformat(texts["at"])
        lines.append(Line(f"task:{task.id}:{number}", at, "task", COORDINATOR, CHECK, body, task))
    recipient = CHECK if task.not_started in ("found", "found_twice", "dropped") else task.member
    body = f"Task {task.n}{redoes}: {task.title}\n{task.brief}\nDone when: {task.done_when}"
    key = f"task:{task.id}:{len(task.rounds) + 1}"
    return [*lines, Line(key, task.round_at, "task", COORDINATOR, recipient, body, task)]


def _ending(run: Subtask) -> str:
    """How a failed run ended, as one sentence."""
    error = " ".join((run.error or "").split()).rstrip(".")
    if error == RESTART_ERROR:
        return "Stopped by a restart, did not finish."
    if (run.metadata_ or {}).get("partial_cap") is True:
        return "Stopped at its token cap, partial report."
    words = _ENDINGS.get(run.final_outcome or "")
    return words or (f"Did not finish: {error}." if error else "Did not finish.")


def _report_line(run: Subtask | None, sender: str, body_max: int, task: TeamTask | None) -> Line | None:
    """What an ended run told the coordinator, as its result says it, or in a sentence how it failed; None for one that
    told it nothing."""
    if run is None or run.completed_at is None:
        return None
    envelope = subtask_envelope(run, body_max)
    if envelope is None:
        return None
    body = _ending(run) if run.status == "failed" else envelope.body
    return Line(f"report:{run.id}", run.completed_at, "report", sender, COORDINATOR, body, task)


def _review_line(view: TaskView) -> Line | None:
    """An ended turn of the review's reviewer or critic: who ran it, as what, on which model and at what cost, never
    what it said (the review reads that; the coordinator hears the outcome from the harness)."""
    task, run = view.task, view.run
    if run is None or run.completed_at is None:
        return None
    ended = "Ended its turn." if run.status == "completed" else _ending(run)
    spent = "no tokens reported" if view.spent is None else f"{view.spent:,} tokens"
    body = (
        f"The {task.member} of the review ({task.persona_name}, model {task.model}, {spent}). {ended} What it said is "
        "the review's own: the outcome reaches the coordinator from the harness."
    )
    return Line(f"report:{run.id}", run.completed_at, "report", task.member, COORDINATOR, body, task)


def refusal_text(error: str) -> str:
    """A refused assignment as the owner reads it: the reason, with the tools by their labels."""
    reason = error.removeprefix("Error: ").removeprefix("only_tools: ").removesuffix(" Nothing was started.")
    return f"Not given: {_TOOL_NAME.sub(lambda m: f'"{TOOL_LABELS[m[0]]}"', reason)}"


def _proposal_lines(p: IntentionProposal) -> list[Line]:
    """What the owner was asked to allow, and what came of it."""
    # Each text of the call is redacted before it is JSON, where its quotes are escaped (``redact_structure`` says why).
    call = continuation.shown_call(p.tool, redact_structure(p.arguments))
    words = continuation.ask_words(p.tool, p.arguments)
    asks = f"{words.lead if words else f'Asks to use: {tool_label(p.tool)}'}\n{p.rationale}\n{call}"
    lines = [Line(f"ask:{p.id}", p.created_at, "ask_owner", COORDINATOR, YOU, asks)]

    def answer(state: str, at: datetime | None, sender: str, body: str) -> None:
        lines.append(Line(f"answer:{p.id}:{state}", at or p.updated_at, "answer", sender, COORDINATOR, body))

    asked = f"{words.yes if words else tool_label(p.tool)}: "
    allowed = p.state in ("cancelled", "expired") and p.decided_by not in (None, "system")  # allowed, then not run
    if allowed or p.state in ("approved", "executing", "executed", "failed"):
        if p.decided_by == AUTO_APPROVAL_ACTOR:
            answer("approved", p.decided_at, NOUS, f"{asked}Approved automatically.")
        else:
            answer("approved", p.decided_at, YOU, f"{asked}Yes, once.")
    if p.state == "rejected":
        answer("rejected", p.decided_at, YOU, f"{asked}No.")
    if p.state == "expired":
        why = "It was not run in time." if allowed else "No answer came in time, so it was not done."
        answer("expired", None, NOUS, f"{asked}{why}")
    if p.state == "cancelled":
        answer("cancelled", None, NOUS, f"{asked}Cancelled with the work it belonged to.")
    if p.state == "executed":
        answer("executed", p.executed_at, NOUS, f"{asked}It was done.")
    if p.state == "failed":
        answer("failed", p.executed_at, NOUS, f"{asked}It did not work. {p.error or ''}".rstrip())
    return lines


async def _proposals(s: AsyncSession, agent_id: str, root_id: UUID) -> list[IntentionProposal]:
    rows = await s.execute(
        select(IntentionProposal).where(
            IntentionProposal.agent_id == agent_id,
            IntentionProposal.root_id == root_id,
            # Only what the owner was shown: a staged one never reached them, and one that was dropped has no arrival.
            IntentionProposal.state != continuation.PROPOSAL_STAGED,
            IntentionProposal.arrival_id.is_not(None),
        )
    )
    return list(rows.scalars())


async def _questions(s: AsyncSession, agent_id: str, root_id: UUID) -> list[ResultInbox]:
    """The questions of the session's chain and the owner's answers to them."""
    member = aliased(Intention)
    answered = ResultInbox.correlation_id.like(f"{continuation.ANSWER_CORRELATION_PREFIX}%")
    rows = await s.execute(
        select(ResultInbox)
        .join(member, and_(member.agent_id == agent_id, member.id == ResultInbox.intention_id))
        .where(
            ResultInbox.agent_id == agent_id,
            ResultInbox.source_kind == continuation.SOURCE_INTENTION_REPORT,
            member.root_id == root_id,
            or_(
                ResultInbox.msg_type == continuation.MSG_QUESTION,
                and_(ResultInbox.msg_type == "INFORM", answered, ResultInbox.arrival_id.is_not(None)),
            ),
        )
        .order_by(ResultInbox.created_at, ResultInbox.id)
    )
    return list(rows.scalars())


def _question_line(row: ResultInbox) -> Line:
    if row.msg_type == continuation.MSG_QUESTION:
        return Line(f"ask:{row.source_id}", row.created_at, "ask_owner", COORDINATOR, YOU, row.body)
    # An answer is written once for each intention it wakes: one line.
    return Line(f"answer:{row.arrival_id}", row.created_at, "answer", YOU, COORDINATOR, row.body)


async def _notes(s: AsyncSession, agent_id: str, row: GoalSession) -> list[GoalJournal]:
    """The owner's notes written while the session was open."""
    query = select(GoalJournal).where(
        GoalJournal.agent_id == agent_id,
        GoalJournal.goal_id == row.goal_id,
        GoalJournal.kind == "owner_note",
        GoalJournal.created_at >= row.started_at,
    )
    if row.ended_at is not None:
        query = query.where(GoalJournal.created_at <= row.ended_at)
    return list((await s.execute(query)).scalars())


async def _refusals(s: AsyncSession, agent_id: str, root_id: UUID) -> list[Any]:
    """The assignments that were refused, by the first line the record of calls keeps: none where that record is off,
    or past its retention."""
    rows = await s.execute(
        select(ToolCallLog.id, ToolCallLog.started_at, ToolCallLog.error_text)
        .where(
            ToolCallLog.agent_id == agent_id,
            ToolCallLog.session_id == f"{continuation.INTENT_SESSION_PREFIX}{root_id}",
            ToolCallLog.tool_name == _ASSIGN,
            ToolCallLog.error_text.is_not(None),
        )
        .order_by(ToolCallLog.started_at)
        .limit(LIMITS_MAX)
    )
    return list(rows)


def _refusal_line(call: Any) -> Line:
    return Line(f"limit:{call.id}", call.started_at, "limit", NOUS, COORDINATOR, refusal_text(call.error_text))


async def lines_of(
    s: AsyncSession, agent_id: str, goal: Goal, row: GoalSession, views: Sequence[TaskView], body_max: int
) -> list[Line]:
    """Every line of one session, oldest first. What one row's lines cannot be made from is logged and left out: the
    others are copied."""
    lines: list[Line] = []

    def add(what: str, made: Callable[[], list[Line | None]]) -> None:
        try:
            lines.extend(line for line in made() if line is not None)
        except Exception as exc:  # the class only: the error's text can repeat a row's
            logger.warning("The lines of %s of team session %s were not made (%s)", what, row.id, type(exc).__name__)

    add("the start", lambda: [_goal_line(goal, row)])
    for view in views:
        add(f"task {view.task.n}", lambda v=view: task_lines(v.task))
        if view.task.purpose == "review":
            add(f"task {view.task.n}'s run", lambda v=view: [_review_line(v)])
        else:
            add(f"task {view.task.n}'s run", lambda v=view: [_report_line(v.run, v.task.member, body_max, v.task)])
    query = select(Subtask).where(Subtask.agent_id == agent_id, Subtask.id == row.first_subtask_id)
    first = (await s.execute(query)).scalar_one_or_none()
    add("the first task", lambda: [_report_line(first, FIRST_TASK, body_max, None)])
    for note in await _notes(s, agent_id, row):
        add("a note", lambda n=note: [Line(f"note:{n.id}", n.created_at, "note", YOU, COORDINATOR, n.text)])
    if row.root_id is not None:
        for proposal in await _proposals(s, agent_id, row.root_id):
            add("a request", lambda p=proposal: _proposal_lines(p))
        for said in await _questions(s, agent_id, row.root_id):
            add("a question", lambda q=said: [_question_line(q)])
        for call in await _refusals(s, agent_id, row.root_id):
            add("a refusal", lambda c=call: [_refusal_line(c)])
    return sorted(lines, key=lambda line: line.at)


# ---- the copy ------------------------------------------------------------------------------------------------------


def kept(goal: Any = Goal) -> Any:
    """Whether the texts of ``goal`` are still kept: it has not ended, or less than ``KEEP_DAYS`` ago."""
    since = func.clock_timestamp() - func.make_interval(0, 0, 0, KEEP_DAYS)
    return or_(goal.finished_at.is_(None), goal.finished_at > since)


@resource_link_scope()
async def copy_session(database: Database, agent_id: str, settings: Any, session_id: UUID) -> int:
    """Write the lines of one team's session that its log does not have yet, in one transaction. Returns how many."""
    async with database.session() as s:
        found = (
            await s.execute(
                select(GoalSession, Goal)
                .join(Goal, Goal.id == GoalSession.goal_id)
                .where(
                    GoalSession.agent_id == agent_id,
                    GoalSession.id == session_id,
                    GoalSession.team.is_(True),
                    kept(),
                )
            )
        ).first()
        if found is None:
            return 0
        row, goal = found
        views = await tasks_of(s, agent_id, row.id)
        # The log is a record, not the members' results: it masks the links they kept, in every line that repeats one.
        kept_by = [v.run.metadata_ for v in views if v.run is not None and isinstance(v.run.metadata_, dict)]
        remember_resource_links({uri for meta in kept_by for uri in meta.get("resource_links", [])})
        lines = await lines_of(s, agent_id, goal, row, views, int(settings.result_inbox_body_max_chars))
        known = set(
            (
                await s.execute(
                    select(TeamMessage.source_key).where(
                        TeamMessage.agent_id == agent_id,
                        TeamMessage.goal_id == row.goal_id,
                        TeamMessage.session_id == row.id,
                    )
                )
            ).scalars()
        )
        new = list({line.key: line for line in reversed(lines) if line.key not in known}.values())[::-1]
        if not new:
            return 0
        values = []
        for line in new:
            files: list[str] = []
            if line.kind == "report" and line.task is not None:
                files = await asyncio.to_thread(task_files, settings.workspace_dir, line.task.root_id, line.task.n)
            values.append(
                {
                    "agent_id": agent_id,
                    "goal_id": goal.id,
                    "session_id": row.id,
                    "task_id": None if line.task is None else line.task.id,
                    "at": line.at,
                    "sender": line.sender,
                    "recipient": line.recipient,
                    "kind": line.kind,
                    "body": redact_output(diagnostic_copy(line.body))[:BODY_MAX],
                    "files": files,
                    "source_key": line.key,
                }
            )
        # The session's key, then the goal's (the insert's own): the order the driver's close takes the rows.
        held = select(GoalSession.id).where(GoalSession.id == row.id).with_for_update(read=True, key_share=True)
        await s.execute(held)
        done = await s.execute(
            insert(TeamMessage).values(values).on_conflict_do_nothing(constraint="uq_team_messages_source")
        )
        await s.commit()
        return done.rowcount


async def clear_old(database: Database, agent_id: str) -> int:
    """Clear the texts of the goals that ended more than ``KEEP_DAYS`` ago: their lines' bodies, and the long texts of
    their tasks. Returns the goals it changed something of."""
    async with database.session() as s:
        ended = select(Goal.id).where(Goal.agent_id == agent_id, Goal.team.is_(True), ~kept())
        lines = await s.execute(
            update(TeamMessage)
            .where(
                TeamMessage.agent_id == agent_id,
                TeamMessage.goal_id.in_(ended),
                TeamMessage.body_cleared_at.is_(None),
            )
            .values(body="", body_cleared_at=func.clock_timestamp())
            .returning(TeamMessage.goal_id)
        )
        goals = set(lines.scalars())
        tasks = await s.execute(
            select(TeamTask)
            .where(TeamTask.agent_id == agent_id, TeamTask.goal_id.in_(ended), TeamTask.brief != CLEARED)
            .with_for_update()
        )
        for task in tasks.scalars():
            goals.add(task.goal_id)
            task.brief = task.done_when = CLEARED
            task.rounds = [{**texts, "brief": CLEARED, "done_when": CLEARED} for texts in task.rounds]
        await s.commit()
        return len(goals)


class TeamLog:
    """The copies and the clearing, for the goal driver's tick and for the event of a committed arrival."""

    def __init__(self, database: Database, agent_id: str, settings: Any) -> None:
        self._db = database
        self._agent_id = agent_id
        self._settings = settings
        self._after: UUID | None = None  # the last ended session a tick looked at
        self._cleared_at: float | None = None

    async def tick(self) -> int:
        """Copy the open sessions, those that ended in the last day, and the next ``BATCH`` of all the others; once in
        ``CLEAR_SECONDS`` clear what is old. Each on its own: one that fails is logged, and never raises here. Returns
        the lines written."""
        written = 0
        try:
            for session_id in await self._sessions():
                written += await self._copy(session_id)
        except Exception as exc:
            logger.warning("The team sessions to copy could not be read (%s); tried again", type(exc).__name__)
        now = time.monotonic()
        if self._cleared_at is None or now - self._cleared_at >= CLEAR_SECONDS:
            try:
                await clear_old(self._db, self._agent_id)
                self._cleared_at = now
            except Exception as exc:
                logger.warning("The old texts of teams were not cleared (%s); tried again", type(exc).__name__)
        return written

    async def on_arrival(self, event: Any) -> None:
        """An arrival of some root was committed: copy its session when it is a team's. Best effort, never raises."""
        try:
            root_id = UUID(str(event.data["root_id"]))
            async with self._db.session() as s:
                session_id = await s.scalar(
                    select(GoalSession.id).where(
                        GoalSession.agent_id == self._agent_id,
                        GoalSession.root_id == root_id,
                        GoalSession.team.is_(True),
                    )
                )
        except Exception as exc:
            logger.warning("A team's log was not copied after an arrival (%s)", type(exc).__name__)
            return
        if session_id is not None:
            await self._copy(session_id)

    async def _copy(self, session_id: UUID) -> int:
        try:
            return await copy_session(self._db, self._agent_id, self._settings, session_id)
        except Exception as exc:  # the class only: the error's text holds the texts of the lines
            name = type(exc).__name__
            logger.warning("The log of team session %s was not copied (%s); tried again", session_id, name)
            return 0

    async def _sessions(self) -> list[UUID]:
        mine = (GoalSession.agent_id == self._agent_id, GoalSession.team.is_(True), kept())
        recent = func.clock_timestamp() - func.make_interval(0, 0, 0, 1)
        live = or_(GoalSession.ended_at.is_(None), GoalSession.ended_at > recent)
        ids = select(GoalSession.id).join(Goal, Goal.id == GoalSession.goal_id).where(*mine)
        async with self._db.session() as s:
            found = list((await s.execute(ids.where(live))).scalars())
            others = ids.where(~live).order_by(GoalSession.id).limit(BATCH)
            if self._after is not None:
                others = others.where(GoalSession.id > self._after)
            page = list((await s.execute(others)).scalars())
        self._after = page[-1] if len(page) == BATCH else None
        return found + page
