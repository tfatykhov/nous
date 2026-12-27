"""F114: ``goal_note`` and ``goal_plan``, the two tools a decision turn of a goal session's root is given.

They are per-turn extra tools (``extra_tools`` of the continuation runner's turn), never registered with a
dispatcher, so no other turn can be offered them; ``nous.api.tool_classes`` classifies them and
``nous.api.tool_policy.INTERNAL_ONLY_EXTRA_TOOLS`` lists them. The executors are bound to one session of one goal and
write as the chain: the actor of every row they write is ``chain`` (``harness`` for the fixed words of a state change
a done claim makes), never the owner, and neither can approve, resume, confirm, cancel or change a goal's limits.
A team's done claim that the check confirms (``_check_done``) is finished by the harness, never by the chain.

Every write is one transaction that takes the session row ``FOR UPDATE`` and then the goal row ``FOR UPDATE`` (the
order the driver's close takes them), re-reads both, and writes targeted columns with a journal row. So a close of the
session, an owner's pause or cancel, or another call of the same chain is either finished before the call reads, and
seen, or waits for the call to commit:

- a step closed while the session is open is counted by the session's close; a step can no longer be closed once
  the session has ended (its outcome is written), and the refusal says so;
- a goal that is no longer active or paused (done, failed or cancelled) takes no write;
- the evidence of a closed step is checked against the session's lineage as of the call (``nous.goals.evidence``),
  a step closes only with a completed subtask or workflow (DAG) of that lineage among its refs (files and recorded
  calls only support one), at most three steps close in one call, and no ref closes two steps of the goal;
- one session writes at most 20 progress notes and 3 done claims, and changes the plan at most 30 times.

The executors never raise: a bad call, or a failure, is a text the model reads, and nothing is written.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nous.autonomy import sandbox, sandbox_files
from nous.brain import continuation
from nous.cognitive.ledger_store import redact_output
from nous.goals import evidence, owner_message, review_flow, team_work
from nous.goals import evidence as goal_evidence
from nous.goals import team as goal_team
from nous.goals.quote import STEP_EVIDENCE_MAX, STEP_EVIDENCE_REF_MAX, STEP_TEXT_MAX, _visible, neutralize
from nous.goals.store import (
    DONE_WHEN_MAX_CHARS,
    JOURNAL_MAX_CHARS,
    MOVED_REF,
    MOVED_TEXT,
    WAITING_REF,
    FinishMoved,
    GoalRefused,
    GoalStore,
    clip,
    moved_row,
    moved_steps,
)
from nous.judge import evidence as judge_evidence
from nous.judge.model_judge import BackgroundModelReportJudge
from nous.judge.slot import Claim, JudgeInput, JudgeOutput
from nous.storage.database import Database
from nous.storage.models import (
    ExecutionLedgerEntry,
    Goal,
    GoalJournal,
    GoalSession,
    Intention,
    IntentionProposal,
    Subtask,
    TeamTask,
    TeamTaskKeep,
    TelegramDelivery,
)

if TYPE_CHECKING:
    from nous.goals.grants import GoalToolGrants

logger = logging.getLogger(__name__)

MAX_STEPS = 20  # the steps one goal_plan call may send
MAX_OPEN_STEPS = 20  # the open steps a plan holds
MAX_PLAN_ENTRIES = 20  # every step the plan holds: brain.goals' CHECK on the plan (migration 113)
STEP_STATUSES = ("open", "closed", "dropped")
NOTE_KINDS = ("progress", "done_claim")
DONE_STATUSES = ("closed", "dropped")
WRITABLE_STATES = ("active", "paused")  # a running session of a paused goal still runs to its end
_STEP_ID = re.compile(r"s(\d{1,4})")
# The owner message of a done claim: one per claim (its source id is derived from the claim's journal seq).
DONE_NAMESPACE = uuid.UUID("5b0c3f8e-7d1a-4f0e-9a51-6d2c8e4b1f14")
MESSAGE_TITLE_CHARS = owner_message.MESSAGE_TITLE_CHARS  # the goal's title, as the done message quotes it
CLOSES_PER_CALL = 3  # plan steps one goal_plan call may close
NOTES_PER_SESSION = 20  # progress notes one session may write (a done claim is not counted)
DONE_CLAIMS_PER_SESSION = 3  # done claims one session may write
# The check of a team's done claim (``goal_auto_finish_mode``): one call of the report judge, two requests at most.
DONE_CHECK_SECONDS = 60.0
DONE_CHECK_REQUESTS = 2
DONE_CHECK_ITEMS = 50  # member runs, and recorded calls of the session, each read at most
# A keep is one call per file: the check reads a summary of each task's keeps instead of the calls (``_kept_items``).
KEEP_TOOL = "box_keep"
KEPT_NAMES = "A JSON list of data, each a file's name as it was kept, then where it was kept from:"
KEPT_PART = "kept_files"  # the status of an item that lists a task's kept files
REASON_CHARS = 200  # the check's reason, as the owner's message and the journal quote it
# A supported verdict with one of these labels leaves the goal waiting for the owner. The other report labels are three,
# so the cut to MAX_LABELS (duplicates dropped first) always keeps one of these that the judge gave.
DONE_CHECK_HOLDING_LABELS = frozenset({"asks_for_verdict", "scope_gap", "claim_not_backed", "evidence_thin"})
# A coordinator's goal_note only: the Dev 4 review found contract choices the lead made itself and never told.
TEAM_DONE_CHECK = (
    "Before a done_claim, compare what was delivered with what members kept, and name in the claim the choices you "
    "made that the goal did not set (such as rounding, defaults or supported runtime versions), or ship them with "
    "the deliverable."
)
# With the owner's team review on: the order of a team's finish (decision 65de7f90).
TEAM_REVIEW_ORDER = (
    "The order: when the work is finished (code pushed to a work branch, not merged), call ready_for_review; fix what "
    "the review finds and call it again; after it passes, deliver where the goal asks, then claim done. A done_claim "
    "before a current pass is refused and changes nothing."
)
# The claim the report judge grades: that the done-when is met, so "supported" is about completion, not only about
# whether the coordinator's words match what was done.
DONE_WHEN_CAP = DONE_WHEN_MAX_CHARS  # read whole up to the most a goal holds; the plan and the claim may be cut
DONE_CLAIM = "Every success criterion of the task is met, so the goal is done. The coordinator's summary: {claim}"


def _kept_parts(head: str, listed: list[list[str]]) -> list[str] | None:
    """``listed`` as texts that each hold ``head`` (with ``{}`` for "i of n") and a whole JSON list of some of its
    entries, each within the judge's field cap, in order; None when one does not read back whole as the judge gets
    it (cut, its JSON broken, or a name changed by redaction)."""
    room = judge_evidence.RESULT_CAP - len(head) - 10  # the "i of n" of each part
    chunks: list[list[list[str]]] = []
    for entry in listed:
        if chunks and len(json.dumps([*chunks[-1], entry], ensure_ascii=False)) <= room:
            chunks[-1].append(entry)
        else:
            chunks.append([entry])
    texts = [
        head.format(f"{i} of {len(chunks)}") + json.dumps(chunk, ensure_ascii=False)
        for i, chunk in enumerate(chunks, 1)
    ]
    for text, chunk in zip(texts, chunks, strict=True):
        seen, _ = judge_evidence._settled(judge_evidence._render_item({"source": "ledger", "result": text}))
        try:
            whole = json.loads(seen["outside_data"]["result"].partition(KEPT_NAMES)[2])
        except ValueError:
            return None
        if whole != chunk:  # what redaction changed (a hex name masked) no longer names its file
            return None
    return texts


def _reason(text: str) -> str:
    """The judge's reason on one line, neutralized and cut: it may echo a member's report, and the journal row that
    quotes it is the harness's."""
    return clip(neutralize(" ".join(_visible(text).split())), REASON_CHARS)


PLAN_CHANGES_PER_SESSION = 30  # goal_plan calls that change the plan, per session
# The kinds of ref that close a step: work of the session that completed. Files and recorded calls only support one.
CLOSING_KINDS = ("subtask:", "dag:")
CLOSE_RULE = (
    "a step is closed by citing a completed subtask or workflow of this session's work (subtask:<id> or dag:<id>); "
    "files and recorded calls may only be added beside one"
)

GOAL_NOTE_SCHEMA: dict[str, Any] = {
    "name": "goal_note",
    "description": (
        "Write a note to the journal of the goal this work belongs to. kind 'progress': what this work did or found, "
        "for the next session. kind 'done_claim': the goal's done-when is met; the goal then waits for the owner, "
        "who confirms it done or resumes it. In a team's session, with every plan step closed or dropped and a member "
        "task completed, a check of what the members reported and what was sent may confirm the claim instead and "
        "finish the goal; the answer says which. For an owner-authorized "
        "Telegram delivery the harness verifies the receipt and outstanding work. Does not end the turn."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": list(NOTE_KINDS)},
            "text": {"type": "string", "description": f"The note, at most {JOURNAL_MAX_CHARS} characters."},
        },
        "required": ["kind", "text"],
    },
}

GOAL_PLAN_SCHEMA: dict[str, Any] = {
    "name": "goal_plan",
    "description": (
        "Change the plan of the goal this work belongs to. Send only the steps you change: a step without an id is "
        "new, a step with an id changes that step, and steps you leave out stay as they are. Close a step with "
        "status 'closed' and 1 to 3 evidence refs from the goal block's list: at least one a completed subtask or "
        "workflow of this session's work (subtask:<id> or dag:<id>); files and recorded calls may be added as "
        "support. A ref closes one step only, and at most 3 steps close in one call. 'dropped' needs no evidence. A "
        "closed step cannot change. The plan holds 20 steps: when a new one needs room, the oldest closed or "
        "dropped steps move to the journal. If any step is refused, nothing is written. Does not end the turn."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "description": "The steps to add or change (not the whole plan).",
                "maxItems": MAX_STEPS,
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "The id of a step to change (s1, s2 ...)."},
                        "text": {"type": "string", "description": f"At most {STEP_TEXT_MAX} characters."},
                        "status": {"type": "string", "enum": list(STEP_STATUSES)},
                        "evidence": {"type": "array", "items": {"type": "string"}, "maxItems": STEP_EVIDENCE_MAX},
                    },
                },
            }
        },
        "required": ["steps"],
    },
}

Executor = Callable[..., Awaitable[tuple[str, bool]]]
FAILED = "Error: the {tool} call could not be completed; nothing was written. Record what you found with {other}."


@dataclass(frozen=True)
class GoalSessionRef:
    """The session a turn's root belongs to, as read when the turn began."""

    goal_id: UUID
    session_id: UUID
    session_n: int
    root_id: UUID
    started_at: datetime
    team: bool = False
    may_request_team: bool = False
    may_make_repository: bool = False  # a team's session may reserve a repository (goal_plan new_repository)


class _Refused(Exception):
    """A call the tool will not carry out; the text says why, in words the model can act on."""


def _plain(text: str) -> str:
    """``text`` without NUL, control characters other than newline and tab, and invisible format characters."""
    return _visible(text)


def _one_line(text: str) -> str:
    return " ".join(_plain(text).split())


class GoalTools:
    """The two executors of one session's turn (``make_goal_tools``). ``tool_grants`` is the runner's view of the
    goals' tool grants (F115 per-goal tools), read again for the goal right after a done claim pauses it."""

    def __init__(
        self,
        database: Database,
        settings: Any,
        store: GoalStore,
        ref: GoalSessionRef,
        *,
        tool_grants: GoalToolGrants | None = None,
        client: Any = None,
    ) -> None:
        self._db = database
        self._client = client
        self.correct = None
        self._settings = settings
        self._store = store
        self._tool_grants = tool_grants
        self._agent_id = store.agent_id
        self._ref = ref
        self._scope = evidence.Scope(
            agent_id=store.agent_id,
            root_id=ref.root_id,
            started_at=ref.started_at,
            workspace_dir=str(getattr(settings, "workspace_dir", "")),
            team=ref.team,
        )

    # ---- the shared transaction --------------------------------------------------------------------------------

    async def _locked(self, s: AsyncSession) -> tuple[GoalSession, Goal]:
        """The session row, then the goal row, each ``FOR UPDATE``: the order the driver's close takes them."""
        row = (
            await s.execute(
                select(GoalSession)
                .where(GoalSession.id == self._ref.session_id, GoalSession.agent_id == self._agent_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        goal = (
            await s.execute(
                select(Goal).where(Goal.id == self._ref.goal_id, Goal.agent_id == self._agent_id).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or goal is None:
            raise _Refused("this goal or its session is gone; nothing was written")
        if goal.state not in WRITABLE_STATES:
            raise _Refused(f"the goal is {goal.state}, so nothing more is recorded for it; nothing was written")
        return row, goal

    async def _written(self, s: AsyncSession, goal: Goal, row: GoalSession, kind: str) -> int:
        """How many journal rows of ``kind`` the chain wrote in this session (read under the session's lock, so two
        calls cannot both pass a limit). Every note and claim counts; of the plan rows, a moved step's row
        (``moved_row``: known by its ref, never by its text) is not a change the chain asked for."""
        query = select(func.count()).where(
            GoalJournal.agent_id == self._agent_id,
            GoalJournal.goal_id == goal.id,
            GoalJournal.session_n == row.n,
            GoalJournal.kind == kind,
            GoalJournal.actor == "chain",
        )
        if kind == "plan":
            query = query.where(~moved_row())
        return int(await s.scalar(query) or 0)

    # ---- goal_note ---------------------------------------------------------------------------------------------

    async def goal_note(self, **kwargs: Any) -> tuple[str, bool]:
        try:
            return await self._goal_note(kwargs), False
        except _Refused as refused:
            return f"Error: {refused}.", True
        except Exception as exc:  # the class only: the error's text can repeat the call's
            logger.warning("F114: goal_note failed (%s)", type(exc).__name__, exc_info=True)
            return FAILED.format(tool="goal_note", other="resolve_intention's note"), True

    async def _goal_note(self, kwargs: dict[str, Any]) -> str:
        kind, text = kwargs.get("kind"), kwargs.get("text")
        if kind not in NOTE_KINDS:
            raise _Refused(f"kind must be one of {', '.join(NOTE_KINDS)}")
        if not isinstance(text, str) or not _plain(text).strip():
            raise _Refused("text is required: what this work did or found, or why the goal is done")
        body = _plain(text).strip()
        page = kwargs.get("page")
        source = kwargs.get("from_online_task")
        if any(key in kwargs for key in ("page", "from_online_task", "correct_task")):
            if not self._ref.team or kind != "progress":
                raise _Refused("Only a team lead can send these progress notes.")
            if "correct_task" in kwargs:
                if self.correct is None or page is not None or source is not None:
                    raise _Refused("Send the correction separately to one running task.")
                return await self.correct(kwargs["correct_task"], body)
            from nous.goals.team_tools import secret_found
            from nous.goals.team_work import PAGE_SECTIONS, shares

            if page not in PAGE_SECTIONS or len(body) > 240 or secret_found(body):
                raise _Refused("Choose a page section and send up to 240 characters without keys or passwords.")
        clipped = len(body) > JOURNAL_MAX_CHARS
        async with self._db.session() as s:
            row, goal = await self._locked(s)
            n, ended, state, reason = row.n, row.ended_at is not None, goal.state, goal.pause_reason
            if kind == "progress" and await self._written(s, goal, row, "progress") >= NOTES_PER_SESSION:
                raise _Refused(
                    f"this session has written {NOTES_PER_SESSION} notes, the most one session may; put what is left "
                    "in resolve_intention's note"
                )
            if kind == "done_claim" and await self._written(s, goal, row, "done_claim") >= DONE_CLAIMS_PER_SESSION:
                raise _Refused(
                    f"this session has claimed the goal done {DONE_CLAIMS_PER_SESSION} times, the most one session "
                    "may; the claims it made are kept for the owner"
                )
            if kind == "done_claim" and row.team and not ended:
                if await s.scalar(
                    select(IntentionProposal.id)
                    .where(
                        IntentionProposal.agent_id == self._agent_id,
                        IntentionProposal.root_id == row.root_id,
                        IntentionProposal.state.not_in(continuation.PROPOSAL_TERMINAL),
                    )
                    .limit(1)
                ) or await s.scalar(
                    select(Intention.id)
                    .where(
                        Intention.agent_id == self._agent_id,
                        Intention.root_id == row.root_id,
                        Intention.state == continuation.STATE_AWAITING_OWNER,
                    )
                    .limit(1)
                ):
                    raise _Refused("the session is waiting for an owner decision; finish it before claiming done")
                if await s.scalar(
                    select(TeamTask.id)
                    .outerjoin(Subtask, Subtask.id == TeamTask.run_id)
                    .where(
                        TeamTask.agent_id == self._agent_id,
                        TeamTask.session_id == row.id,
                        or_(Subtask.status.in_(("pending", "running")), TeamTask.not_started == "waiting"),
                    )
                    .limit(1)
                ):
                    raise _Refused(
                        "a member task is still open or waits for other tasks; wait for its result before claiming done"
                    )
            reviewed: list[str] = []  # the PASS the claim is made under, which both automatic finishes look for
            unreviewed = False
            if kind == "done_claim" and row.team:
                if not review_flow.enabled(self._settings):
                    unreviewed = True  # a late claim too: kept as before, never without its audit line
                    self._store.publish_needs(s, off=True, day=None)  # not committed once the review is on
                elif ended:  # a late call: a claim is made in an open session, under its work's PASS
                    raise _Refused(f"session {n} has ended, so it claims nothing; nothing was claimed")
                else:
                    passed, why = await review_flow.current_pass(s, self._settings, goal, row)
                    if passed is None:
                        raise _Refused(f"{why}; nothing was claimed")
                    reviewed = [f"{review_flow.REVIEW_REF}{passed.id}"]
                    # The day the PASS was checked for, checked again with a fresh clock before the commit.
                    day = review_flow.applicable_day(self._settings, goal, row, row.started_at)
                    self._store.publish_needs(s, off=False, day=day)
            if page:
                if ended or not row.team or state != "active" or goal.pending_request:
                    raise _Refused("Update the page in an active team session.")
                audience, origin = "private", ""
                if source is not None:
                    if (type(source) is not int or not 0 < source <= 10000
                            or self._settings.team_online_shared_mode != "on"):
                        raise _Refused("Online sharing requires a source task and the owner's sharing setting.")
                    found = (await s.execute(
                        select(TeamTask, Subtask.result).join(Subtask, Subtask.id == TeamTask.run_id)
                        .where(TeamTask.agent_id == self._agent_id, TeamTask.goal_id == goal.id,
                               TeamTask.session_id == row.id, TeamTask.n == source,
                               TeamTask.purpose != "review", Subtask.agent_id == self._agent_id,
                               Subtask.status == "completed", Subtask.final_outcome == "completed")
                    )).first()
                    if (not found or not shares(found[0].side, found[0].tools) or found[0].server_run
                            or secret_found(found[1] or "") or body not in (found[1] or "")):
                        raise _Refused("Quote the summary of a finished, shareable online task in this session.")
                    audience, origin = "online", f" from task {source}"
                reviewed = [f"page:{audience}:{page}"]
                body = f"[{audience} {page}{origin}] {body}"
            claim = self._store.add_journal_row(s, goal.id, kind, body, actor="chain", session_n=n, evidence=reviewed)
            if unreviewed:
                self._store.add_journal_row(
                    s,
                    goal.id,
                    "state",
                    "The owner has the team review off: this done claim was not reviewed.",
                    actor="harness",
                    session_n=n,
                )
            waiting = told = checking = finished = False
            goal_id, session_id = goal.id, row.id
            verify_delivery = kind == "done_claim" and state == "active" and not ended and bool(goal.delivery_rule)
            if kind == "done_claim" and state == "active" and not ended and not verify_delivery:
                await s.flush()  # the claim's seq keys the owner's message: one message per claim
                claim_seq, checking = claim.seq, self._may_check(row, goal)
                # A claim to be checked is told to the owner after the check, which runs with no lock held.
                waiting, told = await self._wait_for_owner(s, goal, row, claim_seq=claim_seq, tell=not checking)
            try:
                await self._store.publish_check(s)
            except FinishMoved as moved:
                raise _Refused(f"{moved}; nothing was claimed") from None
            await s.commit()
        if verify_delivery:
            result = await self._store.verify_delivery(goal_id)
            if self._tool_grants is not None:
                await self._tool_grants.refresh_goal(goal_id)
            return result
        if waiting and checking:
            finished, told = await self._check_done(goal_id, session_id, claim_seq, body)
        if waiting and self._tool_grants is not None:
            # F115: the paused goal's tools stop for the rest of this turn too; a failed read clears the view.
            await self._tool_grants.refresh_goal(goal.id)
        said = "Noted" + (f" (clipped to {JOURNAL_MAX_CHARS} characters)" if clipped else "") + "."
        if ended:
            said += f" Session {n} has ended; the note is kept under it."
        if kind == "done_claim":
            if ended:
                said += " A claim from an ended session changes nothing: the goal stays as it is; the claim is kept."
            elif finished:
                said += (
                    " A check confirmed it against what the members reported and what was sent: the goal is done and "
                    "this session is closed" + (", and the owner has been told." if told else ".")
                )
            elif waiting and told:
                said += " The goal now waits for the owner, who has been told and confirms it done or resumes it."
            elif waiting:
                said += (
                    " The goal now waits for the owner, who confirms it done or resumes it; no message could be sent, "
                    "so the owner finds it on the Goals screen."
                )
            else:
                said += f" The goal is {state} ({reason}), so it stays as it is; the claim is kept for the owner."
        return said

    async def _wait_for_owner(
        self, s: AsyncSession, goal: Goal, row: GoalSession, *, claim_seq: int, tell: bool = True
    ) -> tuple[bool, bool]:
        """A done claim of an open session on an active goal: paused for the owner (``waiting_for_owner``), its next
        wake cleared, a harness ``state`` row in fixed words, and one message to the owner for this claim (keyed by
        the claim's journal seq). The goal is locked. ``(paused, told)``: told only when the message was written."""
        result = await s.execute(
            update(Goal)
            .where(Goal.id == goal.id, Goal.agent_id == self._agent_id, Goal.state == "active")
            .values(state="paused", pause_reason="waiting_for_owner", next_wake_at=None, updated_at=_now())
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            return False, False
        sandbox_files.goals_change_with(s)
        note = f"Waiting for the owner: session {row.n} claimed that the goal is done. Only the owner can finish it."
        if not tell:
            note = note.replace("Only the owner can", "Unless a check confirms the claim, only the owner can")
        self._store.add_journal_row(
            s, goal.id, "state", note, actor="harness", session_n=row.n, evidence=[f"{WAITING_REF}{row.n}"]
        )
        return True, await self._tell_owner(s, goal, claim_seq) if tell else False

    def _may_check(self, row: GoalSession, goal: Goal) -> bool:
        """Whether a done claim is checked before the owner is asked: a team's one-off goal, with the owner's switch on
        and a client to ask (a goal that runs every day keeps its own close of the day)."""
        on = getattr(self._settings, "goal_auto_finish_mode", "off") == "on"
        return on and row.team and goal.daily_at_minute is None and self._client is not None

    async def _check_done(self, goal_id: UUID, session_id: UUID, claim_seq: int, claim: str) -> tuple[bool, bool]:
        """The check of a team's done claim, with the goal already waiting for the owner: confirmed (the report judge's
        ``supported`` on a whole record), the goal is finished and the owner told; anything else, or a failure, leaves
        it waiting and the owner is told as for any claim, also when the turn is cut off meanwhile. ``(finished,
        told)``."""
        verdict, why, finished = None, "no answer", False
        try:
            try:
                # What the members made may hold private data: only an enabled model, through the app's own client.
                from nous import worker_options

                models = (self._settings.outside_judge_model, self._settings.background_model)
                model = next(
                    (m for m in models if isinstance(m, str) and worker_options.configured(self._settings, m)), None
                )
                record, why = None, "no available model for the check"
                if model is not None:
                    record, why = await self._done_record(goal_id, claim)
                if record is not None:
                    judge = BackgroundModelReportJudge(self._client, model)
                    verdict = await judge.grade(record, timeout=DONE_CHECK_SECONDS, max_calls=DONE_CHECK_REQUESTS)
                    why = verdict.verdict if verdict.status == "ok" else "no answer"
                    # A report, the plan or the claim may be cut to fit; the done-when must be read whole.
                    cut = judge_evidence.CUT_MARKER in (record.subject.get("success_criteria") or "")
                    if record.evidence_truncated or cut:
                        verdict, why = None, "too much to check"
            except Exception as exc:
                logger.warning("Goal %s: the check of a done claim failed (%s)", goal_id, type(exc).__name__)
            # Text in the record that tried to set the verdict, or work that covers less than the done-when, never
            # finishes a goal, whatever the verdict.
            if (
                verdict is not None
                and verdict.status == "ok"
                and verdict.verdict == "supported"
                and not DONE_CHECK_HOLDING_LABELS & set(verdict.labels)
            ):
                note = "Finished: a check confirmed the done claim against what the members reported and what was sent."
                if verdict.reason:
                    note += f" Its reason: {_reason(verdict.reason)}"
                try:
                    finished = await self._store.finish_confirmed(goal_id, session_id, note=note, claim_seq=claim_seq)
                except Exception as exc:
                    logger.warning("Goal %s: a confirmed claim was not finished (%s)", goal_id, type(exc).__name__)
                why = "the goal changed while it was checked"
        except asyncio.CancelledError:
            # The goal already waits and the owner was not told yet: tell the owner before the cancellation goes on.
            await asyncio.shield(self._told_after_check(goal_id, claim_seq, finished, "the check was cut off", None))
            raise
        return finished, await self._told_after_check(goal_id, claim_seq, finished, why, verdict)

    async def _told_after_check(
        self, goal_id: UUID, claim_seq: int, finished: bool, why: str, verdict: JudgeOutput | None
    ) -> bool:
        """The owner's message after the check: the goal is done, or it waits (with a journal line saying why). False
        when nothing was written, as when the owner answered meanwhile."""
        try:
            async with self._db.session() as s:
                if finished:
                    goal = await s.get(Goal, goal_id)
                    reason = verdict.reason if verdict is not None else None
                    told = goal is not None and await self._tell_finished(s, goal, claim_seq, reason)
                else:
                    row, goal = await self._locked(s)
                    if (goal.state, goal.pause_reason) != ("paused", "waiting_for_owner"):
                        return False  # the owner answered meanwhile
                    text = f"A check did not confirm the done claim ({why}"
                    if verdict is not None and verdict.reason and verdict.status == "ok":
                        text += f": {_reason(verdict.reason)}"
                    self._store.add_journal_row(s, goal.id, "state", text + ").", actor="harness", session_n=row.n)
                    told = await self._tell_owner(s, goal, claim_seq)
                await s.commit()
                return told
        except Exception as exc:
            logger.warning("Goal %s: the owner was not told of a checked claim (%s)", goal_id, type(exc).__name__)
            return False

    async def _done_record(self, goal_id: UUID, claim: str) -> tuple[JudgeInput | None, str]:
        """The record the check reads: the goal's title, done-when and plan, the claim, each member run of the goal
        (its status, the finish check's verdict and its report), what each kept (``_kept_items``) and the session's
        recorded calls other than its keeps. None, and why not,
        when the claim is not checked: a plan step still open, no member task completed, a completed report no finish
        check passed as clean, a send whose outcome is not known, or more rows than are read."""
        async with self._db.session() as s:
            goal = await s.get(Goal, goal_id)
            if goal is None:
                return None, "the goal is gone"
            plan = [step for step in goal.plan or [] if isinstance(step, dict)]
            if any(step.get("status") == "open" for step in plan):
                return None, "a plan step is still open"
            runs = list(
                await s.scalars(
                    select(Subtask)
                    .join(TeamTask, and_(TeamTask.run_id == Subtask.id, TeamTask.agent_id == Subtask.agent_id))
                    .where(TeamTask.agent_id == self._agent_id, TeamTask.goal_id == goal_id)
                    .order_by(Subtask.created_at.desc())
                    .limit(DONE_CHECK_ITEMS)
                )
            )
            checks = [judge_evidence._finish_check_verdict((run.metadata_ or {}).get("finish_check")) for run in runs]
            if not any((run.status, run.final_outcome) == ("completed", "completed") for run in runs):
                return None, "no member task completed"
            if "flagged" in checks:
                return None, "the finish check flagged a member's report"
            # A report no finish check passed is only the member's word, which a page it read may have shaped.
            done = [check for run, check in zip(runs, checks, strict=True) if run.status == "completed"]
            if any(check != "clean" for check in done):
                return None, "a member's report was not checked"
            E = ExecutionLedgerEntry
            calls = (
                await s.execute(
                    select(E.tool_name, E.status, E.result_summary, E.created_at)
                    .where(*goal_evidence._ledger_where(self._scope, any_status=True), E.tool_name != KEEP_TOOL)
                    .order_by(E.created_at.desc())
                    .limit(DONE_CHECK_ITEMS)
                )
            ).all()
            # A send whose outcome is not known, here or as a Telegram receipt, is the owner's to look at.
            unknown = await s.scalar(
                select(TelegramDelivery.goal_id)
                .where(
                    TelegramDelivery.agent_id == self._agent_id,
                    TelegramDelivery.goal_id == goal_id,
                    TelegramDelivery.state == "unknown",
                )
                .limit(1)
            )
            # Also a send of an earlier session of the goal: a session closes without its sends settled. This reads
            # every call, keeps too, that the list above leaves out.
            unsettled = await s.scalar(
                select(ExecutionLedgerEntry.id).where(*goal_evidence.unsettled_where(self._agent_id, goal_id)).limit(1)
            )
            if unknown is not None or unsettled is not None or any(c.status in ("pending", "unknown") for c in calls):
                return None, "a send's outcome is not known"
            if len(runs) == DONE_CHECK_ITEMS or len(calls) == DONE_CHECK_ITEMS:
                return None, "too much to check"
            kept, why = await self._kept_items(s, goal_id, runs)
            if kept is None:
                return None, why
            subject = {
                "task": goal.title,
                "success_criteria": goal.done_when,
                "plan": "\n".join(f"{step.get('id')} [{step.get('status')}] {step.get('text')}" for step in plan),
            }
        items: list[dict[str, Any]] = []
        for run, check in zip(runs, checks, strict=True):
            summary = (run.report_jsonb or {}).get("summary")
            items.append(
                {
                    "source": "spawned_task",
                    "status": run.final_outcome or run.status,
                    "finish_check": check,
                    "report": summary if isinstance(summary, str) else None,
                    "at": run.created_at.timestamp(),
                }
            )
        for call in calls:
            failed = call.status != "success"
            item = {"source": "ledger", "tool": call.tool_name, "status": call.status, "is_error": failed}
            items.append(item | {"result": call.result_summary, "at": call.created_at.timestamp()})
        items.extend(kept)
        said = Claim(
            judge_evidence.REPORT_CLAIM_GRADER, judge_evidence.REPORT_CLAIM_GRADE, DONE_CLAIM.format(claim=claim)
        )
        caps = {"success_criteria": DONE_WHEN_CAP}
        record = await asyncio.to_thread(
            judge_evidence.assemble, "goal_done", goal_id, subject, said, items, subject_caps=caps
        )
        return record, ""

    async def _kept_items(
        self, s: AsyncSession, goal_id: UUID, runs: list[Subtask]
    ) -> tuple[list[dict[str, Any]] | None, str]:
        """Ledger items of what member runs kept: per run that kept a file or tried to, its box_keep calls and how many
        failed, and what the try that ran last holds by the rules of the kept list (``team_work.this_try``; complete
        only when its collection was sealed, never partial, and its run completed). A run that did not complete has
        no output to show. Tasks are named by session and number, as numbers repeat across sessions. The files, by
        the path each was kept as, follow in items of their own, as the member's data in whole JSON lists that fit a
        field. A source path that redaction would change (a generated service name) is left out and counted; the
        name a file was kept as is never left out. ``(None, why)`` when such a name would be masked, or a list would
        not reach the judge whole."""
        E = ExecutionLedgerEntry
        by_id = {run.id: run for run in runs}
        tried: dict[UUID, list[int]] = {}
        counted = (
            select(E.subtask_id, E.status, func.count())
            .where(E.agent_id == self._agent_id, E.tool_name == KEEP_TOOL, E.subtask_id.in_(list(by_id)))
            .group_by(E.subtask_id, E.status)
        )
        for run_id, status, n in await s.execute(counted):
            tried.setdefault(run_id, [0, 0])[status != "success"] += n
        rows = await s.execute(
            select(
                TeamTask.run_id,
                TeamTask.n,
                TeamTask.lost_runs,
                GoalSession.n.label("session"),
                TeamTaskKeep.files,
                TeamTaskKeep.sealed_at,
                TeamTaskKeep.partial,
            )
            .join(GoalSession, and_(GoalSession.id == TeamTask.session_id, GoalSession.agent_id == self._agent_id))
            .outerjoin(TeamTaskKeep, team_work.this_try(self._agent_id))
            .where(TeamTask.agent_id == self._agent_id, TeamTask.goal_id == goal_id, TeamTask.run_id.in_(list(by_id)))
            .order_by(GoalSession.n, TeamTask.n)
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            run = by_id[row.run_id]
            at = run.created_at.timestamp()
            ok, failed = tried.get(row.run_id, (0, 0))
            if row.files is None and not ok + failed:
                continue  # kept nothing and never tried
            # One file per path it was kept as; the sources it was kept from (one or more) go with it.
            kept: dict[str, list[str]] = {}
            for entry in row.files or []:
                if isinstance(entry, dict) and isinstance(entry.get("kept_as"), str):
                    sources = kept.setdefault(entry["kept_as"], [])
                    if isinstance(entry.get("source"), str) and entry["source"] not in sources:
                        sources.append(entry["source"])
            label = f"Session {row.session}, task t{row.n}"
            if (run.status, run.final_outcome) != ("completed", "completed"):
                ended = f"ended {run.final_outcome or run.status}" if run.status not in ("pending", "running") else ""
                state, said = "output_unavailable", f"its run {ended or 'has not ended'}, so no output"
                kept = {}  # what a run that did not complete kept is not its output
            elif row.sealed_at is not None:
                state, said = "complete", f"{len(kept)} files kept, its collection ended complete"
            elif row.partial:
                state, said = "partial", f"{len(kept)} files listed, but a keep was lost: the list is partial"
            elif row.files is not None:
                state, said = "not_sealed", f"{len(kept)} files listed, its collection did not end complete"
            else:
                state, said = "no_manifest", "no list of what its last try kept"
            text = f"{label}: {said}. {ok + failed} box_keep calls, {failed} failed."
            if row.lost_runs:
                text += f" {row.lost_runs} earlier tries were lost."
            listed, hidden = [], 0
            for path, sources in kept.items():
                name = path.rpartition("/")[2]
                if redact_output(name) != name:
                    return None, "a kept file name cannot be shown"
                shown = [source for source in sources if redact_output(source) == source]
                hidden += len(sources) - len(shown)
                listed.append([name, *shown])
            parts = _kept_parts(f"{label}, its kept files, part {{}}. {KEPT_NAMES} ", listed)
            if parts is None:
                return None, "too much to check"
            if parts:
                text += f" Its files follow in {len(parts)} part(s)."
            if hidden:
                text += f" {hidden} source paths not shown."
            item = {"source": "ledger", "tool": KEEP_TOOL, "status": state, "is_error": state != "complete"}
            items.append(item | {"result": text, "at": at})
            items.extend(
                {"source": "ledger", "tool": KEEP_TOOL, "status": KEPT_PART, "result": p, "at": at} for p in parts
            )
        # A keep of the session that no member run above made (another run, or none) is counted, never dropped.
        stray = (
            select(E.status, func.count())
            .where(
                *goal_evidence._ledger_where(self._scope, any_status=True),
                E.tool_name == KEEP_TOOL,
                or_(E.subtask_id.is_(None), E.subtask_id.not_in(list(by_id))),
            )
            .group_by(E.status)
        )
        counts = {status: n for status, n in await s.execute(stray)}
        if counts:
            failed = sum(n for status, n in counts.items() if status != "success")
            text = f"{sum(counts.values())} box_keep calls of this session not tied to a member run, {failed} failed."
            item = {"source": "ledger", "tool": KEEP_TOOL, "status": "not_attributed", "is_error": failed > 0}
            items.append(item | {"result": text, "at": self._scope.started_at.timestamp()})
        return items, ""

    async def _tell_finished(self, s: AsyncSession, goal: Goal, claim_seq: int, reason: str | None) -> bool:
        """The owner's message of a goal the check finished: fixed words, the goal by its ref and title, and the check's
        one-line reason (the judge's own words, cut and neutralized like a title), never text the chain wrote."""
        ref = owner_message.label(goal)
        body = (
            f"Goal {ref} {owner_message.quoted_title(goal)} was finished by the check: it confirmed the done-when "
            "against what the team reported and sent. Its journal on the Goals screen says what was done."
        )
        if reason:
            body += f" The check's reason: {_reason(reason)}"
        return await owner_message.tell_owner(
            s,
            self._agent_id,
            self._settings,
            goal=goal,
            source_id=uuid.uuid5(DONE_NAMESPACE, f"{goal.id}:finished:{claim_seq}"),
            title=f"Goal {ref} is done",
            body=body,
        )

    async def _tell_owner(self, s: AsyncSession, goal: Goal, claim_seq: int) -> bool:
        """The done claim's message to the owner: one fixed sentence naming the goal by its ref and its title (the
        owner-approved charter's, on one line, quoted and bounded), and what only the owner can do. No text the chain
        wrote and no command line (``owner_message``). True when written."""
        ref = owner_message.label(goal)
        body = (
            f"Goal {ref} {owner_message.quoted_title(goal)} says it is done; only you can finish it: on the Goals "
            "screen, confirm it done or resume it."
        )
        return await owner_message.tell_owner(
            s,
            self._agent_id,
            self._settings,
            goal=goal,
            source_id=uuid.uuid5(DONE_NAMESPACE, f"{goal.id}:done:{claim_seq}"),
            title=f"Goal {ref} may be done",
            body=body,
        )

    # ---- goal_plan ---------------------------------------------------------------------------------------------

    async def goal_plan(self, **kwargs: Any) -> tuple[str, bool]:
        try:
            return await self._goal_plan(kwargs), False
        except _Refused as refused:
            return f"Error: {refused}.", True
        except Exception as exc:
            logger.warning("F114: goal_plan failed (%s)", type(exc).__name__, exc_info=True)
            return FAILED.format(tool="goal_plan", other="goal_note"), True

    async def _goal_plan(self, kwargs: dict[str, Any]) -> str:
        if "new_repository" in kwargs:
            if "steps" in kwargs:
                raise _Refused("reserve a repository in a separate call from a plan edit")
            return await self._new_repository(kwargs["new_repository"])
        if "request_team" in kwargs:
            if "steps" in kwargs:
                raise _Refused("request a team in a separate call from a plan edit")
            return await self._request_team(kwargs["request_team"])
        entries = _entries(kwargs.get("steps"))
        async with self._db.session() as s:
            row, goal = await self._locked(s)
            if await self._written(s, goal, row, "plan") >= PLAN_CHANGES_PER_SESSION:
                raise _Refused(
                    f"this session has changed the plan {PLAN_CHANGES_PER_SESSION} times, the most one session may; "
                    "nothing was written"
                )
            if not row.team and any("waits_for" in entry for entry in entries):
                raise _Refused("only a team plan can name steps it waits for")
            plan = [dict(step) for step in goal.plan or [] if isinstance(step, dict)]
            already_closed = {step["id"] for step in plan if step.get("status") == "closed"}
            moved_rows = await moved_steps(s, self._agent_id, goal.id)
            changes, cited, problems = await self._apply(
                s, plan, entries, ended=row.ended_at is not None, moved_rows=moved_rows
            )
            if row.team and goal.delivery_rule:
                problem = delivery_edit_problem(goal.delivery_rule, goal.plan or [], plan)
                if problem:
                    problems.append(problem)
            if row.team:
                problem = _dependency_problem(plan, already_closed)
                if problem:
                    problems.append(problem)
            open_steps = sum(1 for step in plan if step.get("status") not in DONE_STATUSES)
            if not problems and open_steps > MAX_OPEN_STEPS:
                problems.append(f"the plan would have {open_steps} open steps; it holds at most {MAX_OPEN_STEPS}")
            moving: list[dict[str, Any]] = []
            if not problems:
                moving, full = await self._make_room(s, goal, plan)
                if full:
                    problems.append(
                        f"the plan is full: it holds {MAX_PLAN_ENTRIES} steps, and the closed ones among them were "
                        "closed in the session still open, so none can leave it yet; drop an open step first"
                    )
            if problems:
                raise _Refused("nothing was written: " + "; ".join(problems))
            if not changes:
                return "Nothing changed: every step you sent is already as you sent it."
            result = await s.execute(
                update(Goal)
                .where(Goal.id == goal.id, Goal.agent_id == self._agent_id, Goal.state.in_(WRITABLE_STATES))
                .values(plan=plan, updated_at=_now())
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                raise _Refused("the goal changed meanwhile; nothing was written")
            note = "\n".join(changes)
            if row.ended_at is not None:
                note += f"\n(Written after session {row.n} had ended.)"
            self._store.add_journal_row(s, goal.id, "plan", note, actor="chain", session_n=row.n, evidence=cited)
            for step in moving:  # one row each: its id and refs stay with it for one-use and step ids
                self._store.add_journal_row(
                    s, goal.id, "plan", _moved_note(step), actor="chain", session_n=row.n, evidence=_moved_refs(step)
                )
            await s.commit()
        if goal.delivery_rule:
            await self._store.check_after_delivery_change(goal.id)
        closed = sum(1 for step in plan if step.get("status") == "closed")
        said = f"Plan updated: {'; '.join(changes)}. It has {len(plan)} steps, {closed} closed."
        if moving:
            said += f" Moved to the journal to make room: {', '.join(str(step.get('id')) for step in moving)}."
        return said

    async def _new_repository(self, name: Any) -> str:
        """Reserves a private repository for this goal under the relay's account; the relay makes it at its first
        use."""
        if not self._ref.team or not self._ref.may_make_repository:
            raise _Refused("this session cannot make a repository")
        if why := sandbox.made_name_problem(name):
            raise _Refused(why)
        login = await asyncio.to_thread(lambda: sandbox_files.relay_login(sandbox_files.read_parts()))
        if login is None:
            raise _Refused("the sandbox's relay has not said its account yet; try again later")
        full = f"{login}/{name}"
        try:
            goal, added = await self._store.add_made_repository(
                self._ref.goal_id, full, session_id=self._ref.session_id, session_n=self._ref.session_n
            )
        except GoalRefused as refused:
            raise _Refused(str(refused)) from None
        left = sandbox.MADE_MAX - len(goal.sandbox_made)
        if not added and full.lower() not in (item.lower() for item in goal.sandbox_repositories):
            return (
                f"{full} was reserved for this goal and the owner removed it from its lists; it is not added again. "
                f"You may make {left} more."
            )
        if not added:
            return f"{full} is already reserved for this goal. You may make {left} more."
        branch = f"nous-box/{sandbox.folder_name(sandbox.goal_ref(goal.short_id))}/"
        return (
            f"Reserved {full}, private. A sandbox member pushes a branch {branch}... there; its first git command "
            f"makes it, with a default branch. This goal may merge in it. You may make {left} more."
        )

    async def _request_team(self, reason: Any) -> str:
        if not isinstance(reason, str) or not 1 <= len(reason) <= 300 or not (reason := _one_line(reason)):
            raise _Refused("give a reason of 1 to 300 characters for forming a team")
        async with self._db.session() as s:
            row, goal = await self._locked(s)
            if (
                not self._ref.may_request_team
                or row.team
                or row.goal_id != goal.id
                or row.root_id != self._ref.root_id
                or row.ended_at is not None
                or not goal_team.can_form(goal, self._settings)
            ):
                raise _Refused("this session cannot request a team")
            root = await s.scalar(
                select(Intention.id).where(
                    Intention.agent_id == self._agent_id,
                    Intention.id == row.root_id,
                    Intention.root_id == row.root_id,
                    Intention.root_cancelled_at.is_(None),
                    Intention.root_expired_at.is_(None),
                    (Intention.deadline.is_(None) | (Intention.deadline > func.clock_timestamp())),
                    Intention.state.in_(continuation.OPEN_STATES),
                )
            )
            if root is None:
                raise _Refused("the session's work has ended")
            if goal.team_formation != "requested":
                if await self._written(s, goal, row, "plan") >= PLAN_CHANGES_PER_SESSION:
                    raise _Refused("this session has reached its plan change limit")
                goal.team_formation = "requested"
                goal.updated_at = _now()
                self._store.add_journal_row(
                    s, goal.id, "plan", f"Requested a team: {reason}", actor="chain", session_n=row.n
                )
                await s.commit()
        return "Team requested for the next scheduled session. This session continues solo."

    async def _make_room(self, s: AsyncSession, goal: Goal, plan: list[dict[str, Any]]) -> tuple[list[dict], bool]:
        """Move the oldest closed or dropped steps out of ``plan`` (in place) while it holds more than
        ``MAX_PLAN_ENTRIES`` steps. A step closed in the goal's session that is still open stays: its close counts it
        (``steps_closed``). ``(moved, full)``: full when the plan is still too long with nothing left that may move."""
        open_n = await s.scalar(
            select(GoalSession.n).where(
                GoalSession.agent_id == self._agent_id, GoalSession.goal_id == goal.id, GoalSession.ended_at.is_(None)
            )
        )

        needed = {dep for st in plan if st.get("status") == "open" for dep in st.get("waits_for", [])}

        if goal.delivery_rule:
            needed.update(delivery_step_ids(goal.delivery_rule, plan))

        def may_move(step: dict[str, Any]) -> bool:
            if step.get("id") in needed:
                return False
            if step.get("status") == "dropped":
                return True
            return step.get("status") == "closed" and (open_n is None or step.get("closed_session") != open_n)

        moving: list[dict[str, Any]] = []
        while len(plan) > MAX_PLAN_ENTRIES:
            oldest = next((i for i, step in enumerate(plan) if may_move(step)), None)
            if oldest is None:
                return moving, True
            moving.append(plan.pop(oldest))
        return moving, False

    async def _apply(
        self,
        s: AsyncSession,
        plan: list[dict[str, Any]],
        entries: list[dict[str, Any]],
        *,
        ended: bool,
        moved_rows: list[list[str]] = (),
    ) -> tuple[list[str], list[str], list[str]]:
        """Apply ``entries`` to ``plan`` in place: ``(changes, cited refs, problems)``. A step closes only with a
        completed subtask or DAG of the lineage among its refs (``CLOSING_KINDS``), at most ``CLOSES_PER_CALL`` a
        call. Each ref is checked against the lineage, and against every ref already closing a step of the goal by
        its canonical form and by what it names (``evidence.identity``: a file however it is named)."""
        by_id = {step.get("id"): step for step in plan if isinstance(step.get("id"), str)}
        used: dict[str, Any] = {}
        for step in plan:
            if step.get("status") == "closed":
                for ref in step.get("evidence") or []:
                    if isinstance(ref, str):
                        used[ref] = used[evidence.identity(self._scope, ref)] = step.get("id")
        moved_ids: set[str] = set()
        for refs in moved_rows:  # the steps the plan moved to the journal: their ids and refs stay taken
            step_id = next((ref[len(MOVED_REF) :] for ref in refs if ref.startswith(MOVED_REF)), "a moved step")
            moved_ids.add(step_id)
            for ref in refs:
                if not ref.startswith(MOVED_REF):
                    used[ref] = used[evidence.identity(self._scope, ref)] = step_id
        already_closed = {key for key, step in by_id.items() if step.get("status") == "closed"}
        closing = [e for e in entries if e.get("status") == "closed" and e.get("id") not in already_closed]
        if len(closing) > CLOSES_PER_CALL:
            return [], [], [f"close at most {CLOSES_PER_CALL} steps in one call; this call closes {len(closing)}"]
        changes: list[str] = []
        cited: list[str] = []
        problems: list[str] = []
        for entry in entries:
            step_id = entry.get("id")
            step = by_id.get(step_id) if step_id is not None else None
            label = step_id or "a new step"
            if step_id is not None and step is None:
                problems.append(f"there is no step {step_id!r}; leave out the id to add a new step")
                continue
            status = entry.get("status")
            if step is not None and step.get("status") == "closed":
                if _differs(step, entry):
                    problems.append(f"step {step_id} is closed and cannot change")
                continue
            if step is None and "text" not in entry:
                problems.append("a new step needs its text")
                continue
            if entry.get("evidence") is not None and status != "closed":
                problems.append(f"{label}: evidence is only for closing a step (status 'closed')")
                continue
            refs: list[str] = []
            if status == "closed":
                if ended:
                    problems.append(
                        f"{label}: this session has ended, so no step can be closed in it; record what you found "
                        "with goal_note, and a later session can close the step with its own evidence"
                    )
                    continue
                raw_refs = entry.get("evidence") or []
                if not 1 <= len(raw_refs) <= STEP_EVIDENCE_MAX:
                    problems.append(f"{label}: closing a step needs 1 to {STEP_EVIDENCE_MAX} evidence refs")
                    continue
                for raw in raw_refs:
                    checked = await evidence.check(s, self._scope, raw)
                    if checked.refusal is not None:
                        problems.append(f"{label}: {checked.refusal}")
                    elif checked.ref in used or checked.identity in used:
                        other = used.get(checked.ref, used.get(checked.identity))
                        problems.append(f"{label}: {checked.ref} already closes step {other}")
                    else:
                        used[checked.ref] = used[checked.identity] = step_id or "a new step of this call"
                        refs.append(checked.ref)
                if len(refs) != len(raw_refs):
                    continue
                if not any(ref.startswith(CLOSING_KINDS) for ref in refs):
                    problems.append(f"{label}: {CLOSE_RULE}")
                    continue
            if step is None:
                step = {"id": _next_id(by_id, moved_ids), "text": entry["text"], "status": "open", "evidence": []}
                plan.append(step)
                by_id[step["id"]] = step
                changes.append(f'added {step["id"]}: "{step["text"]}"')
            elif "text" in entry and entry["text"] != step.get("text"):
                step["text"] = entry["text"]
                changes.append(f'changed {step["id"]}: "{step["text"]}"')
            if "waits_for" in entry and entry["waits_for"] != step.get("waits_for", []):
                step["waits_for"] = entry["waits_for"]
                changes.append(f"changed what {step['id']} waits for")
            if status is not None and status != step.get("status"):
                if status == "closed":
                    step.update(status="closed", evidence=refs, closed_session=self._ref.session_n)
                    cited += refs
                    changes.append(f"closed {step['id']} with {', '.join(refs)}")
                else:
                    was = step.get("status")
                    step.update(status=status, evidence=[])
                    step.pop("closed_session", None)
                    verb = "dropped" if status == "dropped" else ("reopened" if was == "dropped" else "opened")
                    changes.append(f"{verb} {step['id']}")
        return changes, cited, problems


def delivery_step_ids(rule: dict, plan: list[dict]) -> set[str]:
    """Traverse both owner-selected steps and all of their plan prerequisites."""
    by_id = {step["id"]: step for step in plan}
    todo = [rule["step_id"], *rule["required_steps"]]
    needed = set()
    while todo:
        step_id = todo.pop()
        if step_id not in needed:
            needed.add(step_id)
            todo.extend(by_id.get(step_id, {}).get("waits_for", []))
    return needed


def delivery_edit_problem(rule: dict, before: list[dict], after: list[dict]) -> str | None:
    previous = {step["id"]: step for step in before}
    current = {step["id"]: step for step in after}
    for step_id in sorted(delivery_step_ids(rule, before) | delivery_step_ids(rule, after)):
        old, new = previous.get(step_id), current.get(step_id)
        if old is None and new is None:
            continue  # The owner may designate future step IDs.
        if new is None or new.get("status") == "dropped":
            return f"Delivery requires step {step_id}; it must stay in the plan."
        if old and (old["text"] != new["text"] or set(old.get("waits_for", [])) - set(new.get("waits_for", []))):
            return f"Delivery protects step {step_id}'s work and prerequisites."
        if step_id == rule["step_id"] and new.get("status") == "closed" and (old or {}).get("status") != "closed":
            return f"The confirmed Telegram receipt closes delivery step {step_id}."
    return None


def _dependency_problem(plan: list[dict[str, Any]], already_closed: set[str]) -> str | None:
    """Reject unknown prerequisites and cycles among open team steps."""
    statuses = {step["id"]: step.get("status") for step in plan}
    graph = TopologicalSorter()
    for step in plan:
        if step.get("status") == "dropped" or step["id"] in already_closed:
            continue
        deps = step.get("waits_for", [])
        for dep in deps:
            if dep not in statuses:
                return f"step {step['id']} waits for unknown step {dep}"
            if step.get("status") == "closed" and statuses[dep] != "closed":
                return f"step {step['id']} waits for {dep} to close"
        graph.add(step["id"], *deps)
    try:
        graph.prepare()
    except CycleError:
        return "the plan has a cycle: a step cannot wait for itself, even through another step"
    return None


def _now() -> Any:
    return func.clock_timestamp()


def _differs(step: dict[str, Any], entry: dict[str, Any]) -> bool:
    """Whether an entry for a closed step asks to change its text or its status (evidence sent again with it is
    not read: a closed step keeps the evidence it was closed with)."""
    if "text" in entry and entry["text"] != step.get("text"):
        return True
    if "waits_for" in entry and entry["waits_for"] != step.get("waits_for", []):
        return True
    return entry.get("status") not in (None, "closed")


def _next_id(by_id: dict[Any, Any], moved_ids: set[str] = frozenset()) -> str:
    """A step id no step of the plan, and no step moved out of it, has had: one past the highest."""
    keys = [*by_id, *moved_ids]
    taken = {int(m.group(1)) for key in keys if isinstance(key, str) and (m := _STEP_ID.fullmatch(key))}
    k = max(taken, default=0) + 1
    return f"s{k}"


def _entries(steps: Any) -> list[dict[str, Any]]:
    """The steps of a call, each checked for its form (no database). Refused as a whole on the first bad one."""
    if not isinstance(steps, list) or not steps:
        raise _Refused("steps must be a non-empty list of step objects")
    if len(steps) > MAX_STEPS:
        raise _Refused(f"send at most {MAX_STEPS} steps")
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for n, raw in enumerate(steps, start=1):
        if not isinstance(raw, dict):
            raise _Refused(f"step {n} must be an object with id, text, status or evidence")
        entry: dict[str, Any] = {}
        if raw.get("id") is not None:
            step_id = raw["id"]
            if not isinstance(step_id, str) or not step_id.strip() or len(step_id) > 20:
                raise _Refused(f"step {n}: id must be the id of a plan step, such as s1")
            step_id = step_id.strip()
            if step_id in seen:
                raise _Refused(f"step {step_id} is sent twice")
            seen.add(step_id)
            entry["id"] = step_id
        if raw.get("text") is not None:
            if not isinstance(raw["text"], str) or not _one_line(raw["text"]):
                raise _Refused(f"step {n}: text must be a sentence")
            text = _one_line(raw["text"])
            if len(text) > STEP_TEXT_MAX:
                raise _Refused(f"step {n}: text is {len(text)} characters; a step is at most {STEP_TEXT_MAX}")
            entry["text"] = text
        if raw.get("status") is not None:
            if raw["status"] not in STEP_STATUSES:
                raise _Refused(f"step {n}: status must be one of {', '.join(STEP_STATUSES)}")
            entry["status"] = raw["status"]
        if raw.get("evidence") is not None:
            refs = raw["evidence"]
            if (
                not isinstance(refs, list)
                or len(refs) > STEP_EVIDENCE_MAX
                or not all(isinstance(r, str) and len(r) <= STEP_EVIDENCE_REF_MAX for r in refs)
            ):
                raise _Refused(
                    f"step {n}: evidence is a list of at most {STEP_EVIDENCE_MAX} refs of at most "
                    f"{STEP_EVIDENCE_REF_MAX} characters"
                )
            if len({r.strip() for r in refs}) != len(refs):
                raise _Refused(f"step {n}: a ref is given twice")
            entry["evidence"] = [_plain(r).strip() for r in refs]
        if "waits_for" in raw:
            deps = raw["waits_for"]
            if (
                not isinstance(deps, list)
                or len(deps) > MAX_PLAN_ENTRIES
                or not all(isinstance(dep, str) and len(dep) <= 20 and _STEP_ID.fullmatch(dep) for dep in deps)
                or len(set(deps)) != len(deps)
            ):
                raise _Refused(f"step {n}: waits_for must list distinct step ids such as s1")
            entry["waits_for"] = deps
        if not entry:
            raise _Refused(f"step {n} says nothing: give an id, a text, a status or evidence")
        entries.append(entry)
    return entries


def make_goal_tools(
    database: Database,
    settings: Any,
    store: GoalStore,
    ref: GoalSessionRef,
    *,
    tool_grants: GoalToolGrants | None = None,
    client: Any = None,
    correct=None,
) -> dict[str, tuple[dict[str, Any], Executor]]:
    """The turn's goal tools in the ``extra_tools`` shape: ``{name: (schema, executor)}``. The F108 ``reason`` the
    runner adds to the offered schema is removed before the call; an executor ignores any argument it does not
    know."""
    tools = GoalTools(database, settings, store, ref, tool_grants=tool_grants, client=client)
    tools.correct = correct
    plan_schema = GOAL_PLAN_SCHEMA
    if ref.may_request_team and not ref.team:
        plan_schema = deepcopy(GOAL_PLAN_SCHEMA)
        plan_schema["description"] += " Send request_team alone to request a team for the next session."
        schema = plan_schema["input_schema"]
        schema["required"] = []
        schema["properties"]["request_team"] = {
            "type": "string",
            "minLength": 1,
            "maxLength": 300,
            "description": "Describe the independent work and roles needed in the next session.",
        }
    note_schema = GOAL_NOTE_SCHEMA
    if ref.team:
        check = f"{TEAM_DONE_CHECK} {TEAM_REVIEW_ORDER}" if review_flow.enabled(settings) else TEAM_DONE_CHECK
        from nous.goals.team_work import PAGE_SECTIONS

        note_schema = deepcopy(GOAL_NOTE_SCHEMA)
        note_schema["description"] += f" {check}"
        note_schema["input_schema"]["properties"].update({
            "page": {"type": "string", "enum": list(PAGE_SECTIONS),
                     "description": "Progress only. Replace this goal page section (240 chars). Private by default."},
            "from_online_task": {"type": "integer", "description": "Share a verbatim part of this online task's "
                                 "summary on the online page, only when sharing is on."},
            "correct_task": {"type": "integer", "description": "Progress only. Send a correction to this running "
                             "task on its next call (500 chars), instead of a journal entry."},
        })
        plan_schema = deepcopy(GOAL_PLAN_SCHEMA)
        plan_schema["input_schema"]["properties"]["steps"]["items"]["properties"]["waits_for"] = {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": MAX_PLAN_ENTRIES,
            "description": "Step ids to finish first. The session cannot send mail, files or connected-service calls "
            "until the prerequisites of its open steps have closed. An empty list clears the prerequisites.",
        }
        if ref.may_make_repository:
            plan_schema["description"] += (
                " Send new_repository alone to reserve a private repository for this goal's code (made at its first "
                "use) before the first task whose deliverable is code (not for a script a task only runs), when no "
                "repository team_status lists suits; check its answer before giving out that task. team_status says "
                "how many more it may make."
            )
            plan_schema["input_schema"]["required"] = []
            plan_schema["input_schema"]["properties"]["new_repository"] = {
                "type": "string",
                "pattern": "^[a-z0-9][a-z0-9-]{0,39}$",
                "description": "The repository's name: 1 to 40 lowercase letters, digits and hyphens. Never the name "
                "of a repository that exists.",
            }
    return {
        "goal_note": (note_schema, tools.goal_note),
        "goal_plan": (plan_schema, tools.goal_plan),
    }


def _moved_note(step: dict[str, Any]) -> str:
    """The journal row that keeps a step the plan moved out: its id and status in fixed words, then its text and its
    refs as written (the journal quotes every entry as data when it is shown)."""
    status = str(step.get("status"))
    where = f", closed in session {step.get('closed_session')}" if status == "closed" else ""
    note = f'{MOVED_TEXT} to make room, kept here: {step.get("id")} ({status}{where}): "{step.get("text", "")}"'
    refs = [str(ref) for ref in step.get("evidence") or []]
    return note + (f"\nEvidence: {', '.join(refs)}" if refs else "")


def _moved_refs(step: dict[str, Any]) -> list[str]:
    return [f"{MOVED_REF}{step.get('id')}", *(str(ref) for ref in step.get("evidence") or [])]
