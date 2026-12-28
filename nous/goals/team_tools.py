"""The coordinator's two tools, for a decision turn of a team's session only: ``task_assign`` gives a member a task, and
``team_status`` shows the session's tasks and what is left.

An assignment reads its input files once, and the bytes it read are what is checked, hashed and copied for the run. A
task whose tools send things out is checked before anything of it exists: its texts go through the spawn gate first, so
what is checked is what the run gets, and no transaction is open while the check waits. Then one transaction, under the
session's and the goal's row locks (the order the driver's close takes them), asks every limit again and writes the task
and its run together. Nothing is started by a refused call.

An assignment has a key, ``<arrival>:<position>``, so a turn that is tried again gets the task it already gave out. The
key is looked up before the check, so a repeat is not checked again.

A task the check stopped twice is asked about: one request to the owner (``continuation.TASK_START``), staged by the
harness under the turn's claim, so the turn ends with ``ask`` and the session waits. It is asked while a yes could start
it (``_judged``). A yes starts that task once, with exactly the text that was checked (``start_asked``); nothing a model
writes starts it. A yes that came when it could not start leaves the task to be asked about again; a no does not.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import traceback
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Text, cast, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nous import team_handoff, team_task, worker_options
from nous.api.execution_context import OutsideMark
from nous.api.tool_classes import (
    BOX_TOOLS,
    MCP_TOOL_PREFIX,
    READ_SKILL,
    SANDBOX_SERVICE_PREFIX,
    McpIdentity,
    mcp_tool_identity,
)
from nous.api.tool_data import IS_DATA, data_lines
from nous.autonomy import sandbox, team
from nous.autonomy.tool_labels import tool_label
from nous.brain import continuation, intentions
from nous.brain.intentions import AUTHORITY_INTERNAL, IntentionSpec
from nous.cognitive.ledger_store import redact_output, secret_matches
from nous.goals import commands, review, review_flow, review_runs, server_work, spend
from nous.goals.store import FinishMoved, GoalStore, format_short_id, grant_identity
from nous.goals.team_work import (
    BLOCKED,
    DONE,
    DROPPED,
    HANDED,
    WAITING,
    TaskView,
    check_artifact_sources,
    shares,
    skill_lines,
    task_files,
    task_text,
    tasks_of,
    waiting_words,
    waits_on,
)
from nous.goals.tools import WRITABLE_STATES, Executor, GoalSessionRef, _plain, _Refused, delivery_step_ids
from nous.heart.censor_actions import CENSOR_REJECTION, gate_subtask_task
from nous.heart.subtasks import MAX_PENDING, SubtaskQueueFull, corrections, queue_correction
from nous.judge import brief_judge, instructions
from nous.storage.database import Database
from nous.storage.models import (
    Goal,
    GoalJournal,
    GoalReview,
    GoalReviewCycle,
    GoalSession,
    Intention,
    IntentionProposal,
    Subtask,
    TeamCheck,
    TeamMessage,
    TeamTask,
)

logger = logging.getLogger(__name__)

# Defined beside the sets and member types checked against it, which import nothing of the goal package.
TEAM_TOOLS = worker_options.TEAM_TOOLS
BROWSER_TOOL = "browser_task"
WEB_TOOLS = {"web_fetch", "web_search"}


def _runs(row: GoalSession, goal: Goal) -> None:
    """Work is frozen only while the session is open and the goal runs: a pause or an owner's request defers it."""
    if row.ended_at is not None:
        raise _Refused(ENDED)
    if goal.state != "active" or goal.pending_request is not None:
        raise _Refused(f"the goal is {goal.pending_request or goal.state}: call ready_for_review when it runs again")


def _confirmed(cycle: GoalReviewCycle | None) -> None:
    """The owner already confirmed this day (its cycle is ``cleared``): a new build or review could authorize nothing
    today, so it waits for the goal's next day."""
    if cycle is not None and cycle.state == "cleared" and cycle.sched_date is not None:
        raise _Refused(
            f"the owner already confirmed day {cycle.sched_date:%Y-%m-%d}: new work and its review wait for the "
            f"goal's next day, {cycle.sched_date + timedelta(days=1):%Y-%m-%d}"
        )


def beside_relay(tools: Sequence[str]) -> bool:
    """Whether ``tools`` may stand beside a relay or a credentialed service of the sandbox: tools of members but
    browser_task, none of which reads private things."""
    return all(name in TEAM_TOOLS and name != BROWSER_TOOL and not worker_options.reach(name)[0] for name in tools)


CONNECTED_WITH: frozenset[str] = frozenset({"cache_retrieve", "write_file"})
_WITH = " and ".join(sorted(CONNECTED_WITH))
LATER_TOOLS: frozenset[str] = frozenset({"bash", "run_python"})

TITLE_MAX, BRIEF_MAX, DONE_WHEN_MAX, JUSTIFY_MAX = 120, 12_000, 500, 500
AFTER_MAX = review_flow.AFTER_MAX
HANDED_FLOOR = 8_000  # characters handed on even when a task's own text uses its share of the cap: the reports
COORDINATOR_SHARE = 0.10
COORDINATOR_MIN = 60_000
FOUND_PER_SESSION = 6  # briefs with standing findings before the session stops checking online work
ROUNDS = 2  # the checks one task gets
CHECK_SECONDS = 75  # the time one check can take, its two requests and the writes around them
LOG_CHARS = 4000

_MEMBER = re.compile(r"[A-Za-z0-9][A-Za-z0-9 -]{0,29}")
# The senders of the team's log and the words for the owner.
_RESERVED = ("Coordinator", "Check", "Nous", "First task", "You", "owner", "system", "reviewer", "critic")
# The review's members (review_runs.ROLES): the harness starts them after ready_for_review, the lead never does.
REVIEW_ONLY = (
    "the reviewer and the critic are the review's own members: ready_for_review starts them, never task_assign"
)

BOX_HINT = (
    "A member whose tools, or whose type's tools, include box_run or box_keep works in the goal's sandbox, if the "
    "owner allowed this goal one: it runs shell commands there with box_run (there is no bash) and keeps files from "
    "there with box_keep. Follow team_status for code. Use a suitable listed repository or reserve one first where "
    "offered. If neither is available, deliver files in the task's out/ folder. With a repository where team_status "
    "says this goal may merge: a sandbox member builds, pushes a nous-box branch and opens its pull request without "
    "merging; then, with after, a second sandbox member (a role from team_status, if one fits) runs its tests, reads "
    "the checks and merges only when both pass, then pulls the default branch and keeps with box_keep each file to "
    "deploy (one a call, at most 20) and a manifest of each one's path in the site; the deploy task, with after on "
    "both tasks and the second's out/ in artifacts, puts each file at that path."
)
# BOX_HINT with the owner's team review on: the work is pushed to a work branch and reviewed before anything is
# delivered; the pull request, the merge and the deploy are delivery tasks, after the pass.
BOX_HINT_REVIEW = (
    "A member whose tools, or whose type's tools, include box_run or box_keep works in the goal's sandbox, if the "
    "owner allowed this goal one: it runs shell commands there with box_run (there is no bash) and keeps files from "
    "there with box_keep. Follow team_status for code. Use a suitable listed repository or reserve one first where "
    "offered. If neither is available, deliver files in the task's out/ folder. For code, a build task's sandbox "
    "member builds, tests and pushes a work branch nous-box/... with no pull request and reports its base and head "
    "SHAs, which ready_for_review takes. A work branch is not delivery. After the pass, where team_status says this "
    "goal may merge: a delivery task's sandbox member opens the pull request, merges only when its checks pass, "
    "pulls the default branch and keeps with box_keep each file to deploy (one a call, at most 20) and a manifest of "
    "each one's path in the site; a deploy task, also delivery, with after on it, puts each file at that path."
)
# The stored proposal error keeps this prefix even at the minimum inbox clipping limit.
CENSOR_FINAL = "Censor veto:"
DROPPED_WORDS = "It was dropped: {who}, and the owner's request for it is withdrawn."
START_FAILED = "Error: the start failed and nothing was started. The owner can be asked again."
NOT_ASKED = "Task {n} is not put to the owner now: {why}. Call team_status again when that has changed."
MAY_USE_SHOWN = 8  # the tools a request to the owner names
FAILED = "Error: {tool} failed and nothing was started. Try once more, or end this step and say what is missing."
DIFFICULTY_MISSING = "give difficulty: simple, standard or hard, as its description says"
CHECK_OFF = (
    "members that can go online are not started: the owner has not turned on the check of their briefs (Limits and "
    "tools, Team). Give out work that does not go online, or end this step and say why"
)
NO_ANSWER = (
    "the check did not answer. Nothing was started. Give out work that does not go online, or end this step and say why"
)
DAY_LIMIT = (
    "today's checks of briefs are used up (the day is counted in UTC). Give out work that does not go online, or end "
    "this step and say why"
)
NO_TIME = "there is no time left for a check in this step; end it with continue or report"
ENDED = "this session has ended: report what came back, and the next session goes on from there"
LAST_ROUND = "this is the last planning round of this session, and no result would reach another: end it with report"

PURPOSES = ("build", "delivery")  # what a lead may give out; a review is the harness's
TASK_ASSIGN_SCHEMA: dict[str, Any] = {
    "name": "task_assign",
    "description": (
        "Give one member of the team a task, which starts in the background; its report comes back to you as a result. "
        "Answer a question with continues and your answer in the brief. It receives the prior report on the same side. "
        "Give web tools only to tasks that must look something up. "
        "Put what the member needs in the brief, "
        "and nothing else. Give the member a type from team_status, or its tools, and a role it lists (persona) when "
        "one fits the work. One task cannot both read private "
        "things and go online. A task that goes online is checked first for details it does not need. With after, it "
        "waits for earlier tasks and starts by itself when they are all done, so you can lay out several steps in one "
        "turn. To deploy what a member built through a connected service, give the deploy task after on every task "
        "it follows and, in artifacts, the out/ folder of the task that kept what is deployed: after a merge, the "
        "files and the manifest it kept from the default branch."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "member": {
                "type": "string",
                "description": "Optional. The member's name, such as 'Researcher 1'. Left out, the member is named "
                "after its type, or 'Member 1', 'Member 2' and so on.",
            },
            "type": {
                "type": "string",
                "description": "Optional. One of the owner's member types that team_status lists: the member gets its "
                "tools, and its role and model unless you name them. Give type or tools, not both.",
            },
            "title": {
                "type": "string",
                "description": f"One line that names the task, at most {TITLE_MAX} characters.",
            },
            "brief": {
                "type": "string",
                "description": f"What to do and all it needs to know, at most {BRIEF_MAX} characters. Name only tools "
                "the member is given; a variable as $NAME, never a key's value.",
            },
            "done_when": {"type": "string", "description": f"When it is done, at most {DONE_WHEN_MAX} characters."},
            "tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Without type, the member's tools: a list of names, and set:<name> for one of the "
                "owner's sets. One name alone is taken too. A sandbox member (set:box) may have box_run, box_keep, "
                "the web, cache_retrieve, read_goal_file and write_file, which writes its notes only; never read_file "
                "or recall_deep. It keeps its files with box_keep.",
            },
            "persona": {
                "type": "string",
                "description": "Optional. One of the roles team_status lists; give one when a role fits its work.",
            },
            "minutes": {
                "type": "integer", "minimum": 60,
                "description": "Optional time for a sandbox or Server task, from 60 up to the owner's limit. "
                "Use for long builds, full test runs and long dry runs. Leave out for research or ratings.",
            },
            "token_cap": {
                "type": "integer", "minimum": 20000, "maximum": 2000000,
                "description": "Defaults to the goal's task cap. Hard tasks may get more, within the owner's ceiling.",
            },
            "difficulty": {
                "type": "string",
                "enum": list(worker_options.DIFFICULTIES),
                "description": "Required for new tasks and retries. Rate how hard the work is to get right and how "
                "quietly errors pass. simple: mechanical work like a lookup, one command, packaging or reporting "
                "hashes. standard: a clear spec where tests catch mistakes, integration, most writing or a re-check "
                "of a narrow change. hard: a precise or graded result where mistakes pass silently, including "
                "mathematics, algorithms, numerical methods, interpreting a spec, concurrency, security, a fix whose "
                "cause is unknown or an audit of such work. The code that is the goal's main deliverable is hard "
                "whenever it is any of these. Checking is not hard by itself.",
            },
            "model": {
                "type": "string",
                "description": "Optional, and normally left out. The member's model is the one named here, else its "
                "member type's model, else the one difficulty picks. Name one of the models team_status lists only "
                "when the task needs it.",
            },
            "inputs": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": team_task.INPUTS_MAX,
                "description": "Optional. Files of the workspace whose text the member is given. A file the owner "
                "attached to this goal, by its folder and name as listed: a PDF is given as its text, a PNG or JPEG "
                "as an image. Inputs are sent with every call of the member: give only what it needs.",
            },
            "job_handle": {
                "type": "string",
                "description": "Resume a job from team_status. Also assign its original relay.",
            },
            "relay": {
                "type": "string",
                "description": "Optional. One owner-approved service relay for this sandbox member. "
                "team_status lists available names. The member then has box_run and only tools that read nothing "
                "private (as set:box).",
            },
            "artifacts": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": team_task.ARTIFACTS_MAX,
                "description": "For a connected service member: files it may send, of online tasks of this goal. "
                "Best a task's whole folder, intentions/<root>/tasks/<number>/out/ (with the slash): every file it "
                "has there, so no name is guessed; or one file, intentions/<root>/tasks/<number>/out/<file>. The "
                "files of a task in after are read when this task starts, and need not exist before. The member is "
                "given each file's nous-artifact: reference, puts it where the content goes in its call, even inside "
                "code, and the service decodes it from base64.",
            },
            "partial": {
                "type": "string", "enum": ["start", "wait", "drop"],
                "description": "With task=N, start that waiting task with the partial results, wait for a follow-up "
                "named in after=[M], or drop it. To change the brief, give it out as a new task.",
            },
            "resume": {
                "type": "integer", "minimum": 1,
                "description": "Use alone to give a task that reached its cap another allowance on the same work.",
            },
            "continues": {
                "type": "integer",
                "description": "Redo or follow up task N. Omit after or use null to inherit its inputs. A failed "
                "input supplies the first done, queued, working or waiting task on each redo branch. The reply "
                "names the inputs or lists the tasks if you need to choose. Give after=[] to take no results.",
            },
            "after": {
                "type": "array",
                "items": {"type": "integer"},
                "maxItems": AFTER_MAX,
                "description": "Optional. The numbers of earlier tasks of this session it waits for. It starts by "
                "itself, at the start of your next turn, once they are all done; if one of them fails or is "
                "cancelled it is not started, and you decide what to do instead. Its tokens are held back while it "
                "waits. A task that goes online waits only on tasks that go online. When it starts it is given each "
                "one's final report and the text files it wrote in out/ and notes/, cut to a share of "
                f"{team_task.INPUTS_CHARS_MAX:,} characters.",
            },
            "task": {
                "type": "integer",
                "description": "Revise a brief stopped once, keeping its inputs, or retry a failed or token-capped "
                "attempt under a new number. If the task or a redo is done or on its way, no new work starts. "
                "Otherwise the latest attempt counts. The reply names skipped blocked tasks. Difficulty retries "
                "use a stronger model when available.",
            },
            "purpose": {
                "type": "string",
                "enum": list(PURPOSES),
                "description": "Optional. delivery: a task that hands on finished work whose review passed, such as an "
                "upload or a merge; it is refused before the review passed and does not change the reviewed work. "
                "Left out: build.",
            },
            "justify": {
                "type": "string",
                "description": f"With task: why a detail is needed, at most {JUSTIFY_MAX}. The check reads it.",
            },
        },
        "required": [],
    },
}
TEAM_STATUS_SCHEMA: dict[str, Any] = {
    "name": "team_status",
    "description": "The tasks of this session: members, how each stands, its files, what is left to give out, and "
    "the member types task_assign takes.",
    "input_schema": {
        "type": "object",
        "properties": {
            "artifact_session": {
                "type": "integer",
                "minimum": 1,
                "description": "List assignable online task outputs from this numbered session of the goal.",
            },
            "artifact_offset": {"type": "integer", "minimum": 0, "description": "Skip this many output paths."},
        },
    },
}


DROP_WHY_MAX = 500
TASK_DROP_SCHEMA: dict[str, Any] = {
    "name": "task_drop",
    "description": (
        "Drop a failed, cancelled, unfinished, blocked or check-stopped task of this session or an earlier one. "
        "This withdraws any pending start request and clears the task for review. Give "
        "its work out again as a new task if it is still needed. The drop is in the goal's journal."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "task": {"type": "integer", "minimum": 1, "description": "The task's number in its session."},
            "session": {
                "type": "integer",
                "minimum": 1,
                "description": "The number of the session the task was given out in. Leave it out for this session.",
            },
            "why": {"type": "string", "description": f"Why it is dropped, at most {DROP_WHY_MAX} characters."},
        },
        "required": ["task", "why"],
    },
}


READY_FOR_REVIEW_SCHEMA: dict[str, Any] = {
    "name": "ready_for_review",
    "description": (
        "Call this once the team's work on this goal is finished, before you deliver it or claim done: an independent "
        "reviewer checks the work against the goal. Every task must be done, dropped (task_drop), or redone by a later "
        "done task (continues). The files you name are frozen as they are now. For code, first have a member push the "
        "finished work to a work branch (nous-box/...): the review fetches the commits you name from the code host, "
        "and one that was not pushed is a finding. Pushing a work branch is not delivery; a merge, a pull request into "
        "the target, a release or a deploy is, and comes after the pass. If the review finds problems, it tells "
        "you what they are: give out the fixes, then call ready_for_review again. After it passes, deliver where the "
        "goal asks (a member's upload or merge is a task with purpose delivery), then claim done with goal_note. Any "
        "other task given out after this call makes the frozen work stale."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "What was done, as the report you would give the owner, at most 4,000 characters. "
                "Name the choices you made that the goal did not set.",
            },
            "outputs": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": review_flow.OUTPUTS_MAX,
                "description": "The files the work made, each relative to the workspace, under "
                "intentions/<root>/tasks/ of this goal's sessions; a folder ends with / and stands for every file "
                "in it. Leave it out when the summary is the whole work.",
            },
            "commits": {
                "type": "array",
                "maxItems": review_flow.COMMITS_MAX,
                "items": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string", "description": "owner/name, a repository of this goal"},
                        "base": {"type": "string", "description": "the full SHA the work started from"},
                        "head": {
                            "type": "string",
                            "description": "the full SHA of the finished work, pushed to a work branch",
                        },
                    },
                    "required": ["repo", "base", "head"],
                },
                "description": "For code in a repository: the commits that hold the work.",
            },
        },
        "required": ["summary"],
    },
}
REVIEW_SAYS = {
    "queued": "is frozen and queued for the review",
    "frozen": "is under review",
    "running": "is under review",
    "pass": "passed the review: deliver it where the goal asks (a member's part as a task with purpose delivery), "
    "then claim done with goal_note",
    "findings": "did not pass: give out the fixes the review named, then call ready_for_review again",
    "unresolved": "is held for the owner: the reviewer and the critic did not agree",
    "failed": "is held for the owner: the review could not run",
}


class StartInDoubt(Exception):
    """A start whose outcome could not be read: the run may exist."""


class _Busy(_Refused):
    """A refusal that a result can lift: a member or a seat is taken, the queue is full, or a task waited on is not
    done. A waiting task it stops goes on waiting; any other refusal of its start blocks it."""


@dataclass(frozen=True)
class Asked:
    """One assignment as it was asked for, checked as far as it can be without the goal's locks. ``tokens``: which
    server each connected service's tool of it is. ``guidance``: what Nous's own rules say of the task; no part of what
    is checked, stored and hashed, and never of a task that goes online."""

    member: str
    title: str
    brief: str
    done_when: str
    tools: tuple[str, ...]
    side: str
    model: str
    persona: Any
    inputs: tuple[str, ...]
    continues: int | None
    retry: int | None
    justify: str | None
    resume_run: uuid.UUID | None = None
    redo_of: tuple[str, int] | None = None  # original verb and number, stable as the chain grows
    tokens: Mapping[str, str] = field(default_factory=dict)
    guidance: str = ""
    approved: bool = False  # the owner's yes to the task ``retry`` as it stands, whatever the check found in it
    rounds: int = 1  # the planning rounds it needs besides those counted already
    relay: team_task.RelayBinding | None = None
    artifact_paths: tuple[str, ...] = ()
    artifacts: tuple[team_task.Artifact, ...] = ()
    after: tuple[int, ...] = ()  # of a new task: the tasks it waits on (a retry keeps its row's)
    accept_partial: bool = False  # only for the lead's explicit start of an unchanged waiting task
    waited: tuple[int, ...] = ()  # dependencies seen before the start, rechecked under the session lock
    note: str = ""  # inherited inputs, skipped tasks and missing tools
    purpose: str = "build"  # or delivery: a task that hands on work whose review passed
    token_cap: int | None = None
    difficulty: str | None = None  # as the lead rated it; None only for a task of before migration 151 (``_stood``)
    model_source: str | None = None  # explicit, type, difficulty or escalated: where ``model`` came from
    help_id: uuid.UUID | None = None
    selection: dict[str, Any] | None = None  # the call's type, model and difficulty (None for each left out)

    @property
    def out(self) -> bool:
        return self.side == "out"

    @property
    def bound(self) -> tuple[str, ...]:
        return team_task.bound_tools(self.tools, self.tokens)

    @property
    def role(self) -> tuple[str | None, int | None]:
        return (None, None) if self.persona is None else (str(self.persona.id), self.persona.version)


@dataclass(frozen=True)
class Numbers:
    """What a session has left, as read in one transaction."""

    left: int
    needed: int
    goal_left: int
    day_left: int
    review: int
    open_members: tuple[str, ...]
    tasks: int
    pending: int
    turns: int


def side_of(tools: tuple[str, ...]) -> str:
    reaches = [worker_options.reach(name) for name in tools]
    if any(out for _private, out in reaches):
        return "out"
    return "private" if any(private for private, _out in reaches) else "neither"


def _seat(member: str) -> str:
    return " ".join(member.split()).casefold()


# What a required text is, said when it is missing.
_WHAT = {
    "title": f": one line of at most {TITLE_MAX} characters that names the task",
    "brief": f": what to do and all it needs to know, at most {BRIEF_MAX:,} characters",
    "done_when": f": when the task is done, at most {DONE_WHEN_MAX} characters",
}


def _no_pick(settings: Any) -> str:
    """Why difficulty picks no model: the owner's list holds no Claude model, or several and none of a known tier."""
    if any("/" in m and worker_options.configured(settings,m) for m in worker_options.model_list(settings)):
        return "difficulty only ranks Claude models. Name the member's model explicitly with model"
    if any(model.startswith(brief_judge.CLAUDE_PREFIX) for model in worker_options.model_list(settings)):
        return "no model of the owner's list can be picked by difficulty: name one of its Claude models with model"
    return "the owner's list has no Claude model for members: the owner must enable one (Limits and tools, Team)"


def _same_choice(task: TeamTask, selection: dict[str, Any]) -> bool:
    """Whether a call that asks for ``selection`` (its type, its model and its difficulty as given) is the replay of
    the call that made ``task``: the first round's when a revision with task=N changed the row since. A row or round of
    before migration 151 recorded only its model: a call with no difficulty that names no model or names its model
    matches it. A call that does not match is checked as a new one."""
    first = task.rounds[0] if task.rounds else {"selection": task.selection, "model": task.model}
    recorded = first.get("selection")
    if recorded is None:
        return selection["difficulty"] is None and selection["model"] in (None, first.get("model"))
    return selection == {key: recorded.get(key) for key in selection}


def _highest_failure(history: review_flow.TaskHistory, continued: int) -> str | None:
    """Include failed siblings, but never climb past completed work."""
    top = history.by_n[continued]
    if top.state != DONE:
        for parent in history.ancestors(continued):
            if parent.state == DONE:
                break
            top = parent
    failed = {
        v.run.model or v.task.model
        for v in (top, *history.under(top.task.n))
        if v.run is not None and (v.run.status == "failed" or v.partial_cap)
    }
    return next((model for model in reversed(worker_options.MODEL_TIERS) if model in failed), None)


def _pick_model(
    settings: Any, difficulty: str, named: str | None, from_type: str | None, floor: str | None, stored: TeamTask | None
) -> tuple[str, str]:
    if named:
        return named, "explicit"
    if from_type:
        return from_type, "type"
    pick = worker_options.model_for(settings, difficulty)
    if pick is None:
        raise _Refused(_no_pick(settings))
    model = worker_options.retry_model(settings, floor, pick)[0] if floor else pick
    if stored is not None:
        tiers = worker_options.MODEL_TIERS
        if stored.model not in tiers or model not in tiers[tiers.index(stored.model) + 1 :]:
            model = stored.model
            if stored.model_source in ("explicit", "type"):
                return model, stored.model_source
    return model, "difficulty" if model == pick else "escalated"


def _drop_reason(task: TeamTask) -> str:
    return "you dropped it" if task.dropped_at is not None else "its member was given other work"


def _partial_choice(task: TeamTask, views: Sequence[TaskView]) -> str:
    partial = [v.task.n for v in views if v.task.n in task.after and v.partial]
    if not partial:
        return ""
    return (
        f"Task {task.n} has partial work from {_task_names(partial)}. Call task_assign with task={task.n} and "
        "partial='start' to use it, partial='wait' with after=[follow-up number], or partial='drop'."
    )


def _task_names(numbers: Sequence[int]) -> str:
    if len(numbers) == 1:
        return f"task {numbers[0]}"
    return f"tasks {', '.join(map(str, numbers[:-1]))} and {numbers[-1]}"


def _input_note(previous: TeamTask, after: Sequence[int], inherit: bool) -> str:
    if inherit:
        return f"It takes the result{'s' if len(after) > 1 else ''} of {_task_names(after)}." if after else ""
    if after:
        return ""
    if previous.after:
        return f"It takes no results; task {previous.n} came after {_task_names(previous.after)}."
    return "It takes no results."


def _skipped(history: review_flow.TaskHistory, n: int, review_on: bool) -> str:
    lines = []
    for view in history.under(n):
        task = view.task
        if task.not_started == BLOCKED and not review_flow.dropped(task):
            drop = f"; drop it with task_drop(task={task.n})" if review_on else ""
            inputs = ", ".join(map(str, task.after))
            lines.append(f"task {task.n} was blocked and skipped; its inputs ({inputs}) are not taken{drop}.")
    return " ".join(lines)


def _model_allowed(settings: Any, model: str) -> None:
    """Refuses a member's model that is off the owner's list or unavailable. Asked when a task is given out or
    taken up again, and under the locks right before its run is made. A run made already keeps its model: one a restart
    cut off and that is queued again (``team_work._settle``) is not asked again, as any work already made is not."""
    problem = worker_options.model_problem(settings, model)
    if problem is not None:
        raise _Refused(problem.rstrip("."))
    if not worker_options.configured(settings,model):
        raise _Refused(
            f"choose one of the enabled Claude models or a configured server model instead of {model[:80]!r}"
        )


def _text(kwargs: dict[str, Any], name: str, limit: int, *, line: bool = False) -> str:
    raw = kwargs.get(name)
    if not isinstance(raw, str):
        raise _Refused(f"{name} is required, as text{_WHAT.get(name, '')}")
    if any(unicodedata.category(ch) == "Cs" for ch in raw):
        raise _Refused(f"{name} holds a character that cannot be stored")
    text = _plain(raw).strip()
    if line:
        text = " ".join(text.split())
    if not text:
        raise _Refused(f"{name} is required, as text{_WHAT.get(name, '')}")
    if len(text) > limit:
        raise _Refused(f"{name} has {len(text):,} characters and may have {limit:,}")
    return text


def _number(kwargs: dict[str, Any], name: str) -> int | None:
    value = kwargs.get(name)
    if value is None:
        return None
    if type(value) is not int or not 1 <= value <= 10_000:
        raise _Refused(f"{name} must be the number of a task")
    return value


def _trace(exc: BaseException) -> str:
    """Where an error came from, without its text: that can repeat what the call was given."""
    return f"{type(exc).__name__}\n{''.join(traceback.format_tb(exc.__traceback__))}"


def _member(kwargs: dict[str, Any]) -> str:
    name = _text(kwargs, "member", 30, line=True)
    if not _MEMBER.fullmatch(name) or _seat(name) in {_seat(word) for word in _RESERVED}:
        raise _Refused(f"member must be 1 to 30 letters, digits, spaces or hyphens, and none of {', '.join(_RESERVED)}")
    return name


# What an assignment is refused with, its text being the reason.
_REFUSALS = (_Refused, team_task.PathRefused, team_task.TeamTaskError, worker_options.WorkerOptionsError)


# What the log redaction masks that a team's text may hold (T1): a variable named, not its value ($NAME, ${NAME},
# <placeholder>), a NAME=value whose value is not random-looking or is a file path, a git commit hash, a file's SHA-256
# and a labelled value of at most SHORT_MAX characters ("secret: no").
_REFERENCE = re.compile(r"[\"'`]?(?:\$\{?[A-Za-z_]\w*\}?|<[^<>\s]{1,40}>)[\"'`]?[.,;:)]*")
_RANDOM = re.compile(r"(?=\S*\d)(?=\S*[A-Za-z])\S{16,}")
SHORT_MAX = 3
_ENDS_LINE = re.compile(r"[\"'`.,;:)\]}]*[ \t]*(?:\r?\n|$)")  # what the pattern took is all of the value
_PLAIN = re.compile(r"[\"'`(]?[A-Za-z]?[a-z]{0,20}(?:['-][a-z]{1,20}){0,3}[\"'`.,;:!?)]{0,4}")  # a word of prose
# One word of a name in a path: letters with a few digits, CamelCase, a number or a short commit hash. A base64 key can
# hold slashes too, but what stands between them mixes cases and digits as no name does.
_WORD = re.compile(
    r"[A-Z]?[a-z]{0,20}\d{0,4}[a-z]{0,4}|[A-Z]{1,20}\d{0,4}|(?:[A-Z][a-z]{2,12}){1,5}\d{0,4}|\d{1,8}|[0-9a-f]{7,12}"
)
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# Words that name a private value, beside the labels of ``_label_of``: a wallet's key has the form of a file hash.
_PRIVATE_WORDS = frozenset(
    "apikey key keys mnemonic pass passphrase password private salt secret seed signer token value wallet".split()
)
_HASH = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_SUM_NAME = re.compile(r" [ *](\S+)[ \t]*(?:\r?\n|$)")  # after the hash in a line of sha256sum: the file's name


def _is_path(value: str) -> bool:
    """Whether ``value``, maybe in quotes, is plainly a file path, or several with colons between them: from a root
    (``/``, ``~/``, ``./``, ``../``, ``$NAME/``) at least two names, else at least three, each made of plain words."""
    bare = value.lstrip("\"'`").rstrip("\"'`.,;:)]}")

    def path(item: str) -> bool:
        root, *names = item.removesuffix("/").split("/")
        rooted = root in ("", "~", ".", "..") or bool(_REFERENCE.fullmatch(root))
        names = names if rooted else [root, *names]
        return len(names) >= (2 if rooted else 3) and all(
            name and (_UUID.fullmatch(name) or all(map(_WORD.fullmatch, re.split(r"[._-]+", name)))) for name in names
        )

    return all(path(item) or _REFERENCE.fullmatch(item) for item in bare.split(":"))


def _is_file_hash(match: re.Match[str], text: str) -> bool:
    """Accept contextual SHA-256 values, never a bare value or one following a credential label."""
    # Bounded, so a long line of hashes costs no more for each. What stands before an earlier hash decided that one.
    line = text[max(0, match.start() - 400) : match.start()].rpartition("\n")[2]
    *earlier, before = _HASH.split(line)
    words = re.findall(r"[A-Za-z]+", before)
    if words:
        parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", before)  # signingKey and APIKey are two words
        return not any(
            word.lower() in _PRIVATE_WORDS or _label_of(word) or word.lower().endswith(("key", "secret", "token"))
            for word in words + parts
        )
    if earlier:
        return True
    name = _SUM_NAME.match(text, match.end())
    return not before.strip(" \t>*`-") and name is not None and not _label_of(name[1])


def _is_short(match: re.Match[str], value: str, text: str) -> bool:
    """Whether a labelled value is too short to be one: at most SHORT_MAX characters that end the line, or that begin
    a line of plain words ("secret: no one ..."). After a password's label only the first: a pass phrase is words."""
    bare = value.strip("\"'`")
    if len(bare) > SHORT_MAX:
        return False
    if _ENDS_LINE.match(text, match.end()):
        return True
    rest = text[match.end() : match.end() + 200].partition("\n")[0]
    return bare.isalpha() and "pass" not in match[1].lower() and all(map(_PLAIN.fullmatch, rest.split()))


def _not_a_secret(match: re.Match[str] | None, text: str) -> bool:
    """Whether one stretch the redaction would mask (``secret_matches``) is no secret in a team's text. None (a value
    of this process's own secrets) never is."""
    if match is None:
        return False
    whole = match.group(0)
    if re.fullmatch(r"[0-9a-f]{40}", whole):
        return True
    if re.fullmatch(r"[0-9a-fA-F]{64}", whole):
        return _is_file_hash(match, text)
    if match.re.groups:  # label: value, the value after the label group
        value = whole[match.end(1) - match.start() :]
        return bool(_REFERENCE.fullmatch(value)) or _is_short(match, value, text)
    if re.match(r"[A-Z_]{2,}=", whole):  # NAME=value; a secret's name (PASSWORD=, TOKEN=) has a rule of its own
        name, value = whole.split("=", 1)
        if _REFERENCE.fullmatch(value) or not _RANDOM.match(value):
            return True
        return not _label_of(name) and _is_path(value)
    return bool(_REFERENCE.fullmatch(re.sub(r"(?i)^bearer\s+", "", whole))) or _is_path(whole)


_KINDS = (  # by the shape of what matched: the kind is told, never the value
    (re.compile(r"(?:AKIA|ASIA)"), "a cloud access-key pattern"),
    (re.compile(r"(?:sk|pk|rk)-|gh[pousr]_|github_pat_|xox[abprs]-|AIza"), "an API-key pattern"),
    (re.compile(r"eyJ"), "a JWT pattern"),
    (re.compile(r"(?i)bearer\s|basic\s"), "an authorization-header pattern"),
    (re.compile(r"://"), "a password-in-a-URL pattern"),
    (re.compile(r"[A-Z_]{2,}="), "an environment-variable pattern"),
    (re.compile(r"[0-9a-fA-F]{32,}$"), "a long hexadecimal string"),
)
# The only words a refusal may name as the label of a value: the word before it, if it is one of these, in this
# spelling, never the text's own (a neighbour such as "pass: s3cret" or the head of a split key is no label).
_LABELS = (
    "access_key",
    "access_token",
    "api_key",
    "apikey",
    "auth",
    "auth_token",
    "authorization",
    "bearer",
    "client_secret",
    "credential",
    "credentials",
    "key",
    "passphrase",
    "passwd",
    "password",
    "private_key",
    "pass",
    "pwd",
    "secret",
    "secret_key",
    "token",
)
_WORD_BEFORE = re.compile(r"(?:^|[\s(,;\"'`])([A-Za-z_][\w-]*)\s{0,2}[:=]?\s*[\"'`]*$")


def _label_of(word: str) -> str:
    """The allowed label word ``word`` is or ends in (``DB_PASSWORD``, ``x-api-key``), in its canonical spelling; "" if
    it is none."""
    w = re.sub(r"[\s:=\"'`]+$", "", word).lower().replace("-", "_")
    return max((lab for lab in _LABELS if w == lab or w.endswith("_" + lab)), key=len, default="")


def _describe(match: re.Match[str] | None, text: str) -> str:
    """What a stretch the redaction masks is, for a refusal: its kind, its length and a label (one of ``_LABELS``, from
    the stretch's own label or the word just before it); no character of the value."""
    if match is None:
        return "a value this server keeps secret"
    whole = match.group(0)
    value = whole[match.end(1) - match.start() :] if match.re.groups else whole
    if re.match(r"[A-Z_]{2,}=", whole):
        value = whole.split("=", 1)[1]
    kind = next((name for pattern, name in _KINDS if pattern.match(whole)), None)
    if kind is None:
        kind = "a labelled value pattern" if match.re.groups else "a long random-looking string"
    word = ""
    if match.re.groups:
        word = match.group(1)
    elif re.match(r"[A-Z_]{2,}=", whole):
        word = whole.split("=", 1)[0]
    elif found := _WORD_BEFORE.search(text[max(0, match.start() - 40) : match.start()]):
        # a window cut inside a word would label with part of it: such a word is left out
        word = found.group(1) if found.start(1) > 0 or match.start() <= 40 else ""
    label = _label_of(word)
    after = f'after "{label}" ' if label else ""
    return f"{after}a {len(value)}-character value ({kind})"


def secret_found(text: str, *, locate: bool = False) -> str | None:
    """What a team's text holds that looks like a password or a key, told safely (``_describe``): None for nothing.
    The first stretch ``_not_a_secret`` does not let through."""
    for match in secret_matches(text):
        if not _not_a_secret(match, text):
            description = _describe(match, text)
            if locate and match is not None:
                offset = match.end(1) if match.re.groups else match.start()
                while offset < len(text) and text[offset] in " :=\t":
                    offset += 1
                line = text.count("\n", 0, offset) + 1
                words = re.findall(r"\S+", text[text.rfind("\n", 0, offset) + 1:offset + 1])
                description += f" at line {line}, word {len(words)}"
            return description
    return None


def holds_secret(text: str) -> bool:
    """Whether a team's text (a brief, an input file) holds what looks like a password or a key: what the log
    redaction would mask, but for the stretches ``_not_a_secret`` lets through."""
    return not all(_not_a_secret(match, text) for match in secret_matches(text))


def _why_refused(refused: BaseException) -> str:
    return str(refused).replace("only_tools", "tools").rstrip(".")  # an argument's name of another tool


def _attached(goal: Goal) -> tuple[str, ...]:
    """The paths of the files the owner attached to the goal (``nous.goals.attachments``), as it lists them."""
    return tuple(str(item.get("path", "")) for item in goal.attachments or [])


def _own_chars(asked: Asked, files: Sequence[team_task.InputFile]) -> int:
    return len(asked.title) + len(asked.brief) + len(asked.done_when) + sum(len(file.text) for file in files)


def _handed_budget(goal: Goal, asked: Asked, files: Sequence[team_task.InputFile]) -> int:
    """The characters the tasks in ``after`` may hand on together: what is left of half the cap (at about 4 characters
    a token) after the task's own text and files, never more than ``INPUTS_CHARS_MAX``."""
    cap = int(asked.token_cap or goal.task_token_cap)
    return min(team_task.INPUTS_CHARS_MAX, max(HANDED_FLOOR, 2 * cap - _own_chars(asked, files)))


def _fits_cap(goal: Goal, asked: Asked, files: Sequence[team_task.InputFile]) -> None:
    """Refuses a task whose own text and input files, at about 4 characters a token, are over half its token cap:
    they are sent with every call of its member. What the tasks in ``after`` hand on is not known yet and not counted.
    shortcut: an image counts as its placeholder text only, count its tokens if images grow common."""
    chars = _own_chars(asked, files)
    cap = int(asked.token_cap or goal.task_token_cap)
    if chars // 4 > cap // 2:
        raise _Refused(
            f"its title, brief, done_when and input files come to about {chars // 4:,} tokens, more than half of its "
            f"cap of {cap:,} tokens, and they are sent with every call of the member. Give it only the part it needs"
        )


def _artifact_items(asked: Asked) -> list[dict[str, Any]]:
    """The artifacts of a task's row: bound, or by name only until the task starts."""
    if asked.artifacts:
        return [{"kind": "artifact", "path": a.path, "digest": a.digest, "size": a.size} for a in asked.artifacts]
    return [{"kind": "artifact", "path": path} for path in asked.artifact_paths]


class _NextSession(_Refused):
    """A valid assignment would have too little room to do useful work."""


class _NextDay(_NextSession):
    """The daily allowance must reset before the task can run."""


class _TotalShort(_Refused):
    """Only a change to the total or the assignment can make this fit."""


def review_reserve(settings: Any, goal: Goal) -> int:
    if not review_flow.enabled(settings):
        return 0
    # One reviewer and one critic. On small sessions keep at least half for building.
    share = max(int(goal.session_budget * COORDINATOR_SHARE), COORDINATOR_MIN)
    useful = max(20_000, (goal.task_token_cap + 1) // 2)
    return min(
        2 * review_runs.review_task_cap(goal, settings),
        max(0, goal.session_budget - share) // 2,
        goal.day_budget // 2,
        max(0, goal.day_budget - useful),
    )


GUIDED = "\n\n"  # between a correction and the guidance a rule adds to it


def _queued(text: str, queued: list[str]) -> bool:
    return any(item == text or item.startswith(text + GUIDED) for item in queued)


def _day_room(goal: Goal, day_left: int, reserve: int) -> int:
    """A day smaller than a session is for building: a review short of the day goes on by itself on the next one."""
    return day_left - (reserve if goal.day_budget >= goal.session_budget else 0)


async def _budgets(s: AsyncSession, row: GoalSession, goal: Goal, views: list[TaskView]) -> tuple[int, int, int]:
    now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
    spent = (await spend.session_spent(s, goal.agent_id, [row.root_id])).get(row.root_id, 0)
    reserved = sum(v.reserved(now) for v in views)
    checks = await s.scalar(
        select(
            func.coalesce(
                func.sum(func.coalesce(TeamCheck.tokens_in, 0) + func.coalesce(TeamCheck.tokens_out, 0)), 0
            )
        ).where(TeamCheck.agent_id == goal.agent_id, TeamCheck.session_id == row.id)
    )
    share = max(int(goal.session_budget * COORDINATOR_SHARE), COORDINATOR_MIN)
    total, today = await spend.goal_spent(s, goal.agent_id, goal.id, now=now)
    unsettled = max(0, spent - int(row.spent or 0)) + reserved + int(checks or 0)
    return (
        int(goal.session_budget) - spent - reserved - int(checks or 0) - share,
        int(goal.total_budget) - total - unsettled,
        int(goal.day_budget) - today - unsettled,
    )


async def extend_task(
    db: Database,
    settings: Any,
    stamp: team_task.TeamTask,
    run_id: uuid.UUID,
    current: int,
    evidence: team_task.CapEvidence,
) -> int | None:
    """Use the assignment lock order and budgets. Only the running member may extend its own cap."""
    if not evidence.progressing() or settings.team_task_extension_mode != "auto":
        return None
    async with db.session() as s:
        row = await s.scalar(
            select(GoalSession)
            .where(
                GoalSession.root_id == stamp.root_id,
                GoalSession.agent_id == settings.agent_id,
                GoalSession.ended_at.is_(None),
            )
            .with_for_update()
        )
        if row is None:
            return None
        goal = await s.get(Goal, row.goal_id, with_for_update=True)
        if goal is None or goal.state != "active" or goal.pending_request:
            return None
        views = await tasks_of(s, settings.agent_id, row.id)
        task = next(
            (
                v.task
                for v in views
                if v.task.id == stamp.task_id and v.task.run_id == run_id and v.run and v.run.status == "running"
            ),
            None,
        )
        if task is None or task.token_cap != stamp.cap or (task.extended_to or task.token_cap) != current:
            return None
        room = min(await _budgets(s, row, goal, views))
        step = round(stamp.cap * settings.team_task_extension_pct / 100)
        new = current + step
        if (
            settings.team_task_extension_mode != "auto"
            or step <= 0
            or step > room - (review_reserve(settings, goal) if task.purpose == "build" else 0)
            or new > min(2_000_000, goal.task_token_cap * settings.team_task_cap_ceiling_x)
        ):
            return None
        task.extended_to = new
        task.extensions += 1
        GoalStore(db, settings.agent_id, settings).add_journal_row(
            s,
            goal.id,
            "extension",
            f"Task {task.n} ({task.member}) got {step:,} more tokens, now {new:,} because it is making progress.",
            actor="harness",
            session_n=row.n,
        )
        await s.commit()
        return new


class TeamTools:
    """The two executors of one decision turn of a team's session (``make_team_tools``). ``arrival_n`` is the number
    this turn's arrival will have, ``deadline`` the turn's end on ``time.monotonic``'s clock, and ``outside`` the turn's
    mark, set when a task that goes online is given out."""

    def __init__(
        self,
        database: Database,
        settings: Any,
        heart: Any,
        store: Any,
        ref: GoalSessionRef,
        *,
        arrival_n: int,
        deadline: float,
        client: Any = None,
        outside: OutsideMark | None = None,
        clock: Callable[[], float] = time.monotonic,
        parent: uuid.UUID | None = None,
    ) -> None:
        self._db = database
        self._settings = settings
        self._heart = heart
        self._store = store
        self._agent_id = store.agent_id
        self._ref = ref
        self._arrival_n = arrival_n
        self._deadline = deadline
        self._client = client
        self.dispatcher = None
        self.help_key = None
        self._outside = outside if outside is not None else OutsideMark()
        self._clock = clock
        self._parent_id = parent  # of a start outside a turn: the intention that asked for it
        self._position = 0  # the assignments this attempt has been answered with a row for
        # Stages a request to the owner under the turn's claim (the continuation runner's); None: nobody is asked.
        self.started_by_itself = 0  # waiting tasks this turn started
        self.gave_out = 0  # tasks this turn's coordinator gave out, waiting or started
        self.ask_owner: Callable[[dict[str, Any], str], Awaitable[Any]] | None = None
        self._asked_about: set[uuid.UUID] = set()
        # Staged requests this turn's assignments cancelled, filled after the commit that did it: the runner's
        # ``state.proposals`` may drop them. ``_withdrawing`` is the (id, was pending) of those not yet settled.
        self.withdrawn: list[uuid.UUID] = []
        self._withdrawing: list[tuple[uuid.UUID, bool]] = []

    @property
    def box_on(self) -> bool:
        return self._settings.box_mode == "on" and team_task.box_ready()

    # ---- task_assign -------------------------------------------------------------------------------------------

    async def ask_nous(self, **kwargs: Any) -> tuple[str, bool]:
        from nous.goals import assistance

        try:
            return await assistance.ask(self, kwargs)
        except Exception as exc:
            logger.warning("Goal consultation failed (%s)", type(exc).__name__)
            return "Nous could not check this step. Continue independent work.", True

    async def correct(self, number: int, text: str) -> str:
        """Check the amendment as part of the brief. Bind delivery to this run, never to a replacement."""
        if type(number) is not int or not 0 < number <= 10000 or not text or len(text) > 500:
            raise _Refused("Give one task number and a correction up to 500 characters")
        if found := secret_found(text):
            raise _Refused(f"Remove a possible key from the correction ({found})")
        async with self._db.session() as s:
            task = await self._task(s, number)
            if task is None or task.purpose == "review" or task.run_id is None or task.dropped_at:
                raise _Refused("Choose a running member task in this session")
            goal = await s.get(Goal, task.goal_id)
            run = await s.get(Subtask, task.run_id)
            if not run or run.status not in ("pending", "running"):
                raise _Refused("The task has ended. Use continues to give the answer")
            previous = corrections(run)
            if _queued(text, previous):
                return f"Already queued for task {number}."
            if len(previous) >= 4:
                raise _Refused("This run already has four corrections")
            run_id, original = task.run_id, task.text_hash
            known = (run.metadata_ or {}).get(team_task.GUIDANCE_KEY)
        try:
            asked = await self._stood(task)
            amended = replace(asked, brief="\n".join([asked.brief, *previous, text]), approved=False)
            amended = await self._gated(amended)
            if amended.out:
                digest = "correction:" + self._digest(goal, amended, [])
                verdict = await self._checked(goal, amended, (), digest, 1)
                if verdict and verdict.blocks:
                    raise _Refused("The online check refused this correction. Remove private or unnecessary details")
        except _REFUSALS as exc:
            raise _Refused(_why_refused(exc)) from exc
        async with self._db.session() as s:
            row, goal = await self._locked(s)
            _runs(row, goal)
            task = await self._task(s, number)
            run = await s.get(Subtask, run_id, with_for_update=True)
            if (not task or task.run_id != run_id or task.text_hash != original or task.dropped_at or not run
                    or run.agent_id != self._agent_id or run.status not in ("pending", "running")):
                raise _Refused("The task changed or ended. Check team_status")
            pending = corrections(run)
            if _queued(text, pending):
                return f"Already queued for task {number}."
            # Guidance of a rule that the run was not given at its start goes with the correction that brought it.
            fresh = amended.guidance if amended.guidance != known else ""
            if not queue_correction(run, previous, f"{text}{GUIDED}{fresh}" if fresh else text):
                raise _Refused("The brief changed. Check the latest correction first")
            s.add(TeamMessage(
                agent_id=self._agent_id, goal_id=goal.id, session_id=row.id, task_id=task.id,
                at=func.clock_timestamp(), sender="Coordinator", recipient=task.member, kind="note",
                body=redact_output(text), source_key=f"correction:{run.id}:{hashlib.sha256(text.encode()).hexdigest()}",
            ))
            await s.commit()
        return f"Queued for task {number} if it makes another call."

    async def task_assign(self, **kwargs: Any) -> tuple[str, bool]:
        if "review" in kwargs:  # a review is the harness's, never a builder's; before the hooks below
            return "Error: task_assign has no argument named review. Nothing was started.", True
        try:
            text, is_error = await self._answered(self._task_assign(kwargs))
        except Exception as exc:
            logger.warning("F124: task_assign failed: %s", _trace(exc))
            text, is_error = FAILED.format(tool="task_assign"), True
        await self._after_drop()
        return f"{text}{await self._ask_about_stopped()}", is_error

    async def _answered(self, work: Awaitable[str]) -> tuple[str, bool]:
        """What ``work`` says, or why it was refused, and whether it was."""
        try:
            return await work, False
        except _REFUSALS as refused:
            return f"Error: {_why_refused(refused)}. Nothing was started.", True

    async def _task_assign(self, kwargs: dict[str, Any]) -> str:
        if "partial" in kwargs:
            return await self._partial(kwargs)
        if "resume" in kwargs:
            n = _number(kwargs, "resume")
            if not n or len(kwargs) != 1:
                raise _Refused("give only resume with the number of the partly done task")
            async with self._db.session() as s:
                task = await self._task(s, n)
                if not task or not task.run_id or task.help_id or task.purpose == "review":
                    raise _Refused(f"task {n} cannot be resumed here")
                run = await s.get(Subtask, task.run_id)
                if run and (run.metadata_ or {}).get("resume_key") == self._key:
                    return self._say_repeated(task, n, True)
            try:
                goal, asked, files = await self._judged(task, resume_run=task.run_id)
                return await self._start(goal, await self._gated(asked), files, task.text_hash, checked=False)
            except (_NextSession, _TotalShort) as short:
                return await self._plan_next(task, short)
        asked = await self._asked(kwargs)
        if isinstance(asked, str):  # the answer to a replay
            return asked
        try:
            answer = await self._assigned(asked)
        except _NextSession as short:
            return await self._plan_next(asked, short)
        return f"{answer}\n{asked.note}" if asked.note else answer

    async def _plan_next(self, work: Asked | TeamTask, short: _Refused) -> str:
        # Session-local numbers and grants cannot be replayed as authority in a new session.
        # Keep the plan as data. Each assignment still goes through the full set of checks.
        resume = isinstance(work, TeamTask)
        marker = f"next-task:{self._key}" + (f":resume:{work.n}" if resume else "")
        daily = isinstance(short, _NextDay)
        async with self._db.session() as s:
            row, goal = await self._locked(s)
            _runs(row, goal)
            if await s.scalar(select(GoalJournal.seq).where(
                GoalJournal.agent_id == goal.agent_id, GoalJournal.goal_id == goal.id,
                GoalJournal.session_n == row.n, GoalJournal.evidence.contains([marker]),
            )):
                return "Already planned for next session. No run started."
            plan = [work]
            location = ""
            if resume:
                views = await tasks_of(s, self._agent_id, row.id)
                source = next((v for v in views if v.task.id == work.id), None)
                if (not source or not source.partial_cap or source.task.run_id != work.run_id
                        or source.run.status != "completed" or review_flow.dropped(source.task)):
                    raise _Refused(f"task {work.n} is no longer paused at its cap")
                now = await s.scalar(select(func.clock_timestamp()))
                plan = [source.task]
                # A wait redirected to a follow-up may point to a newer task.
                affected = {work.n}
                while affected:
                    dependents = [
                        v.task for v in views if v.task.not_started == WAITING and affected.intersection(v.task.after)
                    ]
                    for task in dependents:
                        task.not_started = DROPPED
                    plan.extend(dependents)
                    affected = {task.n for task in dependents}
                for task in plan:
                    task.dropped_at = task.updated_at = now
                    task.dropped_why = f"Cannot resume task {work.n}: {short}. Planned for next session."
                if review_flow.enabled(self._settings):
                    cycle = await review_flow.current_cycle(s, self._agent_id, goal.id)
                    if cycle and any(t.purpose == "build" and t.cycle_n == cycle.n for t in plan):
                        await review_flow.bump_rev(s, cycle, now)
                folder = team_task.task_folder(row.root_id, work.n).path
                location = f"Continue from {folder}/ and the report of run {work.run_id} (task {work.n}).\n"
            for index, task in enumerate(plan):
                evidence = [marker]
                if daily:
                    evidence.append("wait-for-day")
                title = "First task next session" if not index else f"After {task.after} of session {row.n}"
                self._store.add_journal_row(
                    s, goal.id, "progress",
                    f"{title}: {task.title}. {task.brief[:1800]}\n"
                    f"{location if not index else ''}Done when: {task.done_when[:600]}",
                    actor="chain", session_n=row.n, evidence=evidence,
                )
            await s.commit()
        if not resume:
            self._position += 1
        reason = f"Cannot resume task {work.n}. Ended {len(plan) - 1} dependent waits. " if resume else ""
        when = " after the UTC day resets" if daily else ""
        return (
            f"{reason}{short}. Planned first next session{when}. No run started. "
            "End this session after outstanding work."
        )

    async def _assigned(self, asked: Asked) -> str:
        async with self._db.session() as s:
            repeated = await self._repeated(s, asked)
            earlier = await self._task(s, asked.retry)  # a task tried again waits on what it waited on before
            if earlier and earlier.not_started == "found_twice" and (earlier.selection or {}).get("web_choice"):
                # Only release the original finding for the usual owner request. Never run or re-judge it here.
                _, goal = await self._locked(s)
                await s.refresh(earlier)
                paths = team_task.as_listed(asked.inputs, self._settings.workspace_dir, _attached(goal))
                digests = [item["digest"] for item in earlier.inputs]
                if (
                    earlier.not_started == "found_twice" and earlier.selection.get("web_choice")
                    and asked.purpose == earlier.purpose and asked.continues == earlier.continues_n
                    and (asked.token_cap or goal.task_token_cap) == earlier.token_cap
                    and paths == tuple(item["path"] for item in earlier.inputs)
                    and self._digest(goal, asked, digests) == earlier.text_hash
                ):
                    earlier.selection = {**earlier.selection, "web_choice": False}
                    await s.commit()
                    return f"Task {asked.retry} still needs the owner's approval."
                raise _Refused("give the work out as a new task or repeat the stopped task unchanged")
        if repeated is not None:
            return repeated
        goal, round_n = await self._first_look(asked)
        after = asked.after or (() if earlier is None else tuple(earlier.after))
        asked = await self._bind_artifacts(asked, after or None)
        listed = _attached(goal)
        asked = replace(asked, inputs=team_task.as_listed(asked.inputs, self._settings.workspace_dir, listed))
        box = not BOX_TOOLS.isdisjoint(asked.tools)
        files = await asyncio.to_thread(team_task.read_inputs, asked.inputs, self._settings, listed, box=box)
        await self._inputs_allowed(asked, listed)
        names = [*asked.artifact_paths, *(a.path for a in asked.artifacts)]  # a folder's files too
        self._no_secret(asked, [*(file.text for file in files), *names])
        _fits_cap(goal, asked, files)
        asked = await self._gated(asked)
        digests = [file.digest for file in files]
        digest = self._digest(goal, asked, digests)
        if asked.out:
            verdict = await self._checked(goal, asked, files, digest, round_n)
            if verdict is not None and verdict.blocks:
                return await self._not_started(asked, digest, digests, round_n, verdict)
            started = await self._start(goal, asked, files, digest, checked=verdict is not None)
            if verdict is None or not verdict.details:
                return started
            # Soft details only (the owner's decision 2026-12-10): the task starts, and the coordinator is told.
            noted = data_lines("\n".join(f"- [{d.kind}] {d.quote!r}: {d.why}" for d in verdict.details))
            return f"{started}\nThe check noted details it does not stop a task for. {IS_DATA}\n{noted}"
        return await self._start(goal, asked, files, digest, checked=False)

    async def _form(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Collect independent argument errors before any check spends money or starts work."""
        problems = []
        try:
            args = dict(await self._typed(kwargs))
        except _REFUSALS as exc:
            args = dict(kwargs)
            problems.append(_why_refused(exc))
        for key, limit in (("brief", BRIEF_MAX), ("title", TITLE_MAX), ("done_when", DONE_WHEN_MAX),
                           ("justify", JUSTIFY_MAX), ("member", 30)):
            if key == "title" and args.get(key) is None:
                brief = args.get("brief")
                if isinstance(brief, str):
                    args[key] = " ".join(args["brief"].split())[:TITLE_MAX]
                continue
            if key in ("justify", "member") and args.get(key) is None:
                continue
            if key == "member" and isinstance(args[key], str) and not args[key].strip():
                args.pop(key)
                continue
            try:
                args[key] = _member(args) if key == "member" else _text(args, key, limit, line=key == "title")
                if found := secret_found(args[key], locate=True):
                    problems.append(
                        f"{key} holds what looks like a password or a key; a task is never given one. "
                        f"It holds {found}. Name a variable as $NAME, never its value; give a provider job by "
                        "its handle from team_status"
                    )
            except _Refused as exc:
                problems.append(str(exc))
        for key in ("task", "continues"):
            try:
                _number(args, key)
            except _Refused as exc:
                problems.append(str(exc))
        after = [] if args.get("after") is None else args["after"]
        if (not isinstance(after, list) or not all(type(n) is int for n in after)
                or len(after) > AFTER_MAX or len(set(after)) != len(after)):
            problems.append(f"after must be a list of at most {AFTER_MAX} different task numbers")
        if after and args.get("task") is not None:
            problems.append("after is for a new task: a task tried again waits on what it waited on before")
        for key in ("inputs", "artifacts"):
            paths = args.get(key, [])
            if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
                problems.append(f"{key} must be a list of file paths")
            elif key == "artifacts" and (len(paths) > team_task.ARTIFACTS_MAX or len(set(paths)) != len(paths)):
                problems.append(f"give at most {team_task.ARTIFACTS_MAX} distinct artifacts to a member")
        if not isinstance(args.get("purpose", "build"), str) or args.get("purpose", "build") not in PURPOSES:
            problems.append("purpose is build or delivery")
        if args.get("model") is not None and not isinstance(args["model"], str):
            problems.append("model must be a model id")
        if args.get("difficulty") is not None and (
            not isinstance(args["difficulty"], str) or args["difficulty"] not in worker_options.DIFFICULTIES
        ):
            problems.append(DIFFICULTY_MISSING)
        if args.get("persona") is not None and not isinstance(args["persona"], str):
            problems.append("persona must be the name of a role")
        if problems:
            names = args.get("tools")
            if isinstance(names, str):
                names = [names]
            if not args.get("type"):
                try:
                    worker_options.resolve_tools(names, self._settings.worker_tool_sets, box=True)
                except worker_options.WorkerOptionsError as exc:
                    problems.append(_why_refused(exc))
            raise _Refused(". ".join(problems))
        return args

    async def _asked(
        self, kwargs: dict[str, Any], *, helper_service: str = "", once: str | None = None,
    ) -> Asked | str:
        """The call checked, or the answer to it when it is a replay of this step. The checks of the call itself come
        first, as a refused call takes no key; then the replay; then the rules of the model, which the owner may have
        changed since the call was first made."""
        settings = self._settings
        if not worker_options.usable(settings):
            raise _Refused(worker_options.off_reason())
        model_named = kwargs.get("model") or None  # before the type fills it in
        type_named = kwargs.get("type")
        kwargs = await self._form(kwargs)
        title, brief, done_when = kwargs["title"], kwargs["brief"], kwargs["done_when"]
        retry, continues = kwargs.get("task"), kwargs.get("continues")
        justify, after = kwargs.get("justify"), kwargs.get("after", [])
        asked_for = kwargs.get("tools")
        if isinstance(asked_for, str):  # one name or set
            asked_for = [asked_for]
        named = asked_for if isinstance(asked_for, list) else []
        later = next((name for name in named if isinstance(name, str) and name in LATER_TOOLS), None)
        server = type_named == "Server"
        if later is not None and not server:
            raise _Refused(f"{later} cannot be given to a member. {await self._instead()}")
        connected = sorted({name for name in named if isinstance(name, str) and name.startswith(MCP_TOOL_PREFIX)})
        if helper_service and server:
            if not helper_service.startswith(MCP_TOOL_PREFIX) or "-svc__" in helper_service:
                raise _Refused("A Server helper takes one approved connected service.")
            connected = [helper_service]
        if "relay" in kwargs or any("-svc__" in name for name in connected):
            async with self._db.session() as s:
                if await s.scalar(select(Goal.sandbox_net).where(Goal.id == self._ref.goal_id)) == "off":
                    raise _Refused(sandbox.OFFLINE)
        rest: Any = [name for name in named if name not in connected] if connected else asked_for
        tools: tuple[str, ...] = ()
        if server:
            tools = server_work.TOOLS
        elif rest or not connected:
            tools = worker_options.resolve_tools(rest, settings.worker_tool_sets, box=True)
            if once != "browser" or tools != (BROWSER_TOOL,):
                await self._tools_allowed(tools)
        tokens = await self._connected(connected, () if helper_service else tools, once=once) if connected else {}
        # Every member reads skills, whatever its list (a saved type's too); its class reads nothing private.
        tools = tuple(sorted({*tools, *connected, READ_SKILL}))
        relay = None
        if "relay" in kwargs:
            name = kwargs["relay"]
            if "box_run" not in tools or not beside_relay(tools):
                raise _Refused(
                    "give a service relay only to a sandbox member with box_run and tools that read nothing private "
                    "(as set:box)"
                )
            if not isinstance(name, str) or (descriptor := (await team_task.relay_credentials()).get(name)) is None:
                raise _Refused("the owner has not allowed that relay; team_status lists the available names")
            relay = team_task.RelayBinding(descriptor.name, descriptor.revision)
        if "job_handle" in kwargs:
            try:
                handle = uuid.UUID(str(kwargs["job_handle"]))
            except ValueError:
                raise _Refused("use the opaque job handle from team_status") from None
            if relay is None or str(handle) != kwargs["job_handle"]:
                raise _Refused("assign the job handle together with its original relay")
            relay = team_task.RelayBinding(relay.name, relay.revision, handle)
            from nous.integrations.provider_jobs import check_jobs

            async with self._db.session() as session:
                if not await check_jobs(
                    session, self._agent_id, self._ref.goal_id, (handle,), relay.name, relay.revision
                ):
                    raise _Refused("this job is unavailable for the goal and relay revision")
        side = side_of(tools)
        if kwargs.get("member") is None:
            label = kwargs["type"].capitalize() if isinstance(kwargs.get("type"), str) else "Member"
            kwargs = {**kwargs, "member": await self._next_member(label, retry, side, continues)}
        member = _member(kwargs)
        connected_in_brief = set(re.findall(r"\bmcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+", brief))
        missing = sorted(set(worker_options.named_tools_outside(brief, tools)) | (connected_in_brief - set(tools)))
        note = ""
        # A type or set is a fixed choice. Add only ordinary, task-local tools to explicit lists.
        if not type_named and not connected and not any(name.startswith("set:") for name in named):
            add = sorted({"write_file", "read_goal_file", "cache_retrieve"}.intersection(missing, TEAM_TOOLS))
            if add:
                repaired = worker_options.resolve_tools([*tools, *add], settings.worker_tool_sets, box=True)
                await self._tools_allowed(repaired)
                if side_of(repaired) == side:
                    tools = repaired
                    missing = sorted(set(missing) - set(add))
                    note = f"Added {', '.join(add)} named in the brief."
        if missing:
            note = f"{note} Note: the brief names {', '.join(missing)}, which this member was not given.".strip()
        inputs, artifacts = kwargs.get("inputs", []), kwargs.get("artifacts", [])
        if artifacts and not connected:
            raise _Refused("only a member with a granted connected service can receive artifacts")
        model, difficulty = kwargs.get("model") or None, kwargs.get("difficulty")
        purpose = kwargs.get("purpose", "build")
        persona = None
        name = (kwargs.get("persona") or "").strip()
        if _seat(name) == review_runs.SKILL:
            raise _Refused(f"{review_runs.SKILL} is the review's own role. {REVIEW_ONLY}")
        # The owner's private skill is closed to members, as a role too: told as a skill there is not. Asked of the name
        # given and of the one found (the lookup matches by the database's lower()).
        private = worker_options.WorkerOptionsError(f"persona {name[:80]!r}: no active skill has this name")
        if name and team.private_skill(name, settings.team_private_skills):
            raise private
        if name:
            persona = await worker_options.resolve_persona(self._heart, settings, name)
            if team.private_skill(persona.name, settings.team_private_skills):
                raise private
        minutes = kwargs.get("minutes")
        timed = server or not BOX_TOOLS.isdisjoint(tools)
        if "minutes" in kwargs and (not timed or type(minutes) is not int or minutes < 1):
            raise _Refused("minutes must be a positive whole number for a sandbox or Server task")
        selection = {"type": type_named, "model": model_named, "difficulty": difficulty}
        redo_of = ("task", retry) if retry else ("continues", continues) if continues else None
        preserved = None
        floor = None
        async with self._db.session() as s:
            # Replay the original call before following newer runs, whose outcomes can change between tries.
            task = await self._replay(s, None, redo_of)
            if task is not None and _same_choice(task, selection):
                same = (task.member, task.title, task.done_when) == (member, title, done_when)
                answer = self._say_repeated(task, None, same)
                return f"{answer}\n{note}" if note else answer
            if redo_of is not None:
                review_on = review_flow.enabled(settings)
                history = review_flow.TaskHistory(await tasks_of(s, self._agent_id, self._ref.session_id))
                skipped = ""
                if retry is not None and retry in history.by_n:
                    previous = self._retry(history, retry, member, title, done_when)
                    if isinstance(previous, str):
                        return f"{previous}\n{note}" if note else previous
                    if previous.run_id is None:
                        if previous.continues_n is not None:
                            continues = previous.continues_n
                            preserved = previous
                        selection["revision_arrival"] = self._arrival_n
                    else:
                        if purpose != previous.purpose:
                            raise _Refused(f"task {retry} is a {previous.purpose} task: a retry keeps its purpose")
                        if continues not in (None, retry):
                            raise _Refused("a failed task retry continues that same task")
                        skipped = _skipped(history, retry, review_on)
                        continues, retry = previous.n, None
                if retry is None and continues is not None and continues in history.by_n:
                    previous = history.by_n[continues].task
                    inherit = kwargs.get("after") is None or redo_of[0] == "task"
                    if inherit:
                        try:
                            after = history.inherited_after(previous, side == "out")
                        except review_flow.InputProblem as exc:
                            raise _Refused(f"{exc}{history.way_out(previous, review_on)}") from exc
                    note = " ".join(filter(None, [_input_note(previous, after, inherit), skipped, note]))
                continued = continues or retry
                if continued is not None and continued in history.by_n:
                    floor = _highest_failure(history, continued)
                    if timed and minutes is None:
                        prior = history.by_n[retry or continued].task
                        minutes = (prior.selection or {}).get("minutes")
        if minutes is not None:
            # Never less than the hour such a task has without it.
            selection["minutes"] = min(max(minutes, team_task.BOX_SECONDS // 60), settings.team_task_max_minutes)
            if minutes > settings.team_task_max_minutes:
                note = f"Time cut to the owner's limit of {settings.team_task_max_minutes} minutes. {note}".strip()
        if difficulty is None:
            raise _Refused(DIFFICULTY_MISSING)
        model, source = _pick_model(settings, difficulty, model_named, model, floor, preserved)
        _model_allowed(settings, model)  # the model the member gets, however it was chosen
        return Asked(
            member=member,
            title=title,
            brief=brief,
            done_when=done_when,
            tools=tools,
            side=side,
            model=model,
            token_cap=kwargs.get("token_cap"),
            difficulty=difficulty,
            model_source=source,
            selection=selection,
            redo_of=redo_of,
            purpose=purpose,
            persona=persona,
            inputs=tuple(inputs),
            relay=relay,
            artifact_paths=tuple(artifacts),
            continues=continues,
            retry=retry,
            justify=justify,
            tokens=tokens,
            after=tuple(after),
            note=note,
        )

    async def _typed(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """The call with what its member type gives: the type's tools, and its role, its model and a member's name where
        the call names none (``_asked`` names the member). Everything is then checked as if the call had named it."""
        if kwargs.get("type") is None:
            return kwargs
        if isinstance(kwargs["type"], str) and _seat(kwargs["type"]) in review_runs.ROLES:
            raise _Refused(REVIEW_ONLY)
        if kwargs.get("tools") is not None:
            raise _Refused("give a member a type or tools, not both")
        if kwargs["type"] == "Server":
            if kwargs.get("persona"):
                raise _Refused("Server has a fixed role.")
            return {**kwargs, "tools": list(server_work.TOOLS)}
        name, types = kwargs["type"], worker_options.member_types(self._settings)
        member_type = types.get(name) if isinstance(name, str) else None
        if member_type is None:
            known = ", ".join(sorted(types)) or "none yet"
            raise _Refused(f"there is no member type {str(name)[:80]!r}. The types: {known}")
        typed = {**kwargs, "tools": list(member_type["tools"])}
        for arg, key in (("persona", "role"), ("model", "model")):
            if not kwargs.get(arg) and key in member_type:
                typed[arg] = member_type[key]
        return typed

    async def _next_member(self, label: str, retry: int | None, side: str, continues: int | None) -> str:
        """``<label> k`` for the first k whose member has no open or waiting task and has not worked the other side
        than ``side`` (the rule of ``_limits``); on a step or a task tried again, the member it was given."""
        async with self._db.session() as s:
            if retry is not None:
                given = await self._task(s, retry)
            else:
                given = await self._replay(s, None, ("continues", continues) if continues else None)
            if given is not None:
                return given.member
            views = await tasks_of(s, self._agent_id, self._ref.session_id)
        other = {"out": "private", "private": "out"}.get(side)
        busy = {
            _seat(v.task.member)
            for v in views
            if v.open
            or v.task.not_started == WAITING
            or (v.task.run_id is not None and v.task.side == other and (other != "private" or v.read_private))
        }
        return next(f"{label} {k}" for k in range(1, len(busy) + 2) if _seat(f"{label} {k}") not in busy)

    async def _connected(
        self, names: Sequence[str], tools: tuple[str, ...], *, once: str | None = None,
    ) -> dict[str, str]:
        """Which server each of ``names``, tools of a connected service, is. Raises unless the owner allowed each to the
        goal and it can be used now, they are of one server, and nothing but ``CONNECTED_WITH`` stands beside them."""
        from nous.goals.grants import identity_token

        if any(name.startswith(SANDBOX_SERVICE_PREFIX) for name in names):
            if len(names) != 1 or BOX_TOOLS.isdisjoint(tools) or not beside_relay(tools):
                raise _Refused(
                    "give one credentialed service to a member with box_run or box_keep and tools that read nothing "
                    "private (as set:box)"
                )
        elif beside := sorted(set(tools) - CONNECTED_WITH - {READ_SKILL}):
            raise _Refused(
                f"a member with a connected service's tool has {_WITH} beside it and nothing else, and here "
                f"{', '.join(beside)}. Give that, and the web, to another member"
            )
        granted, usable = await self._granted()
        if once and len(names) == 1:
            from nous.goals.grants import offered_now

            identity = mcp_tool_identity(names[0])
            if (not self._settings.goal_tool_grants_enabled or not identity
                    or identity_token(identity) != once or not offered_now(names[0], lifted=True)):
                raise _Refused("The approved service changed or is unavailable")
            granted[names[0]] = identity
            usable.append(names[0])
        tokens, servers = {}, set()
        for name in names:
            identity = granted.get(name)
            if identity is None:
                raise _Refused(
                    f"{name[:80]} can be given to a member only when the owner allowed it to this goal, by this name"
                    f"{self._named(usable)}"
                )
            if name not in usable:
                raise _Refused(f"{name[:80]} is allowed to this goal and cannot be used now{self._named(usable)}")
            tokens[name] = identity_token(identity)
            servers.add(identity.server_id)
        if len(servers) > 1:
            raise _Refused("a member has the tools of one connected service: give each service to a member of its own")
        return tokens

    async def _granted(self) -> tuple[dict[str, McpIdentity], list[str]]:
        """The tools of connected services the owner allowed to the goal, each as it was allowed, and the names of those
        that can be used now."""
        from nous.goals.grants import offered_now

        if not getattr(self._settings, "goal_tool_grants_enabled", False):
            return {}, []
        found = {
            grant.tool: grant_identity(grant)
            for grant in await self._store.tool_grants(self._ref.goal_id, include_standing=True)
        }
        granted = {name: identity for name, identity in found.items() if identity is not None}
        usable = [n for n, identity in granted.items() if offered_now(n, lifted=mcp_tool_identity(n) == identity)]
        return granted, sorted(usable)

    @staticmethod
    def _named(usable: Sequence[str]) -> str:
        return (
            f". Of this goal's connected services a member can be given, with {_WITH} only: {', '.join(usable)}"
            if usable
            else ""
        )

    async def _tools_allowed(self, tools: tuple[str, ...]) -> None:
        for name in tools:
            if name not in TEAM_TOOLS:
                allowed = ", ".join(sorted(TEAM_TOOLS))
                _allowances, usable = await self._granted()
                raise _Refused(
                    f"{name[:80]} cannot be given to a member of a team. The tools of members: {allowed}"
                    f"{self._named(usable)}"
                )
        if BROWSER_TOOL in tools:
            granted = {grant.tool for grant in await self._store.tool_grants(self._ref.goal_id, include_standing=True)}
            if BROWSER_TOOL not in granted:
                raise _Refused(f"{BROWSER_TOOL} can be given to a member only when the owner allowed it to this goal")

    def _box_refusal(self, goal: Goal, tools: tuple[str, ...]) -> str | None:
        """Why this goal's member cannot get the tools of the sandbox among ``tools``, or None."""
        named = sorted(BOX_TOOLS.intersection(tools))
        if not named:
            return None
        why = sandbox.goal_refusal(self._settings, goal) if team_task.box_ready() else "this server has no sandbox"
        return None if why is None else f"{', '.join(named)} cannot be given to a member: {why}"

    async def _instead(self) -> str:
        """What a coordinator that asked for a shell can do."""
        async with self._db.session() as s:
            goal = await s.get(Goal, self._ref.goal_id)
        if goal and commands.enabled(self._settings) and server_work.current(goal) and goal.state == "active":
            return server_work.GUIDE
        if goal is not None and self._box_refusal(goal, ("box_run",)) is None:
            return f"Give it {worker_options.SET_PREFIX}box: it runs its commands in the sandbox with box_run"
        if commands.enabled(self._settings):
            return server_work.OFF
        return "Commands are only for a goal that has the sandbox. " + commands.NOT_ALLOWED

    async def _repeated(self, s: AsyncSession, asked: Asked) -> str | None:
        """The answer to an assignment an earlier try of this step made already. None for a new one."""
        task = await self._replay(s, asked.retry, asked.redo_of)
        if task is None or (asked.resume_run and task.run_id == asked.resume_run):
            return None
        same = (task.member, task.title, task.done_when) == (asked.member, asked.title, asked.done_when)
        return self._say_repeated(task, asked.retry, same)

    def _assignment_key(self, redo_of: tuple[str, int] | None) -> str:
        return self._key if redo_of is None else f"{self._key}:{redo_of[0]}:{redo_of[1]}"

    async def _replay(self, s: AsyncSession, retry: int | None, redo_of: tuple[str, int] | None) -> TeamTask | None:
        """A revision reuses its row. A new assignment takes its own position and verb."""
        query = select(TeamTask).where(TeamTask.agent_id == self._agent_id, TeamTask.session_id == self._ref.session_id)
        if retry is not None:
            return await s.scalar(query.where(TeamTask.n == retry, TeamTask.run_id.is_not(None)))
        task = await s.scalar(query.where(TeamTask.assign_key == self._assignment_key(redo_of)))
        if task is None and redo_of is not None and redo_of[0] == "continues":
            # Before verb keys, only an unrevised continuation could have this bare key and parent.
            task = await s.scalar(
                query.where(TeamTask.assign_key == self._key, TeamTask.continues_n == redo_of[1], TeamTask.rounds == [])
            )
        return task

    def _retry(
        self, history: review_flow.TaskHistory, n: int, member: str, title: str, done_when: str
    ) -> TeamTask | str:
        """The row to revise or retry, or the repeat answer if no new assignment is needed."""
        original = history.by_n[n]
        task = original.task

        def repeated(row: TeamTask) -> str:
            same = (row.member, row.title, row.done_when) == (member, title, done_when)
            return self._say_repeated(row, n, same)

        revised = (task.selection or {}).get("revision_arrival") == self._arrival_n
        if revised and task.not_started not in (*review_flow.STOPPED, DROPPED):
            return repeated(task)
        if task.run_id is None and task.not_started != "found":
            return task  # _round explains why waiting, blocked, held and dropped tasks cannot be revised
        if review_flow.usable(original):
            return repeated(task)
        below = history.under(n)
        if redo := history.newest_usable(n):
            if redo.state == DONE:
                answer = f"Task {n} was already redone as task {redo.task.n}, which is done. Nothing new was started."
            else:
                answer = repeated(redo.task)
            if task.run_id is None:
                return answer
            problems = history.unready(below, review_flow.enabled(self._settings), omit=redo)
            return "\n".join([answer, *problems])
        if task.run_id is None:
            return task
        last = next((v for v in reversed(below) if v.task.not_started not in (BLOCKED, DROPPED)), original)
        previous = last.task
        same_turn = (previous.selection or {}).get("revision_arrival") == self._arrival_n or (
            previous.assign_key.startswith(f"{self._arrival_n}:")
        )
        if same_turn or last.run is None or not (last.run.status == "failed" or last.partial_cap):
            return repeated(previous)
        return previous

    @property
    def _key(self) -> str:
        return self.help_key or f"{self._arrival_n}:{self._position + 1}"

    def _say_repeated(self, task: TeamTask, retry: int | None, same: bool) -> str:
        if retry is None:
            self._position += 1
        if task.not_started in (WAITING, BLOCKED):
            return (
                f"Task {task.n}, {task.title!r}, was already given out by an earlier try of this step, to wait for "
                "other tasks. Nothing new was started. team_status says how it stands."
            )
        if task.run_id is None:
            return (
                f"Task {task.n}, {task.title!r}, was not started by an earlier try of this step: the check found "
                f"details it does not need. Nothing new was started. {self._next_round(task)}"
            )
        by = " by an earlier try of this step" if retry is None else ""
        said = f"Task {task.n}, {task.title!r}, was already given out{by}."
        return f"{said} Nothing new was started." + ("" if same else " If you need different work, call again.")

    @staticmethod
    def _next_round(task: TeamTask) -> str:
        if task.not_started == "found":
            return f"Call again with task={task.n} and difficulty, and a brief without them or with justify, once."
        if task.not_started == DROPPED:
            return DROPPED_WORDS.format(who=_drop_reason(task))
        if (task.selection or {}).get("web_choice"):
            return f"Waiting for the lead's choice on task {task.n}."
        return (
            "It will not be started unless the owner says so. Giving its member another task drops it and withdraws "
            "the request."
        )

    # ---- the limits --------------------------------------------------------------------------------------------

    async def _first_look(self, asked: Asked) -> tuple[Goal, int]:
        """The limits, with no lock, before anything costs; and the round a check of this assignment would be."""
        async with self._db.session() as s:
            row = await s.get(GoalSession, self._ref.session_id)
            goal = await s.get(Goal, self._ref.goal_id)
            if row is None or goal is None:
                raise _Refused("this goal or its session is gone")
            views, _ = await self._limits(s, row, goal, asked)
            if asked.purpose == "build" and review_flow.enabled(self._settings):
                now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
                day = review_flow.applicable_day(self._settings, goal, row, now)
                if day is not None:
                    _confirmed(
                        await s.scalar(
                            select(GoalReviewCycle).where(
                                GoalReviewCycle.agent_id == goal.agent_id,
                                GoalReviewCycle.goal_id == goal.id,
                                GoalReviewCycle.sched_date == day,
                            )
                        )
                    )
        return goal, self._round(views, asked)

    def _round(self, views: list[TaskView], asked: Asked) -> int:
        if asked.retry is None:
            return 1
        view = next((v for v in views if v.task.n == asked.retry), None)
        if view is None:
            raise _Refused(f"there is no task {asked.retry} in this session")
        if view.task.relay != self._relay_row(asked):
            raise _Refused("a retry must keep its original relay and revision")
        if asked.resume_run:
            if (not view.partial_cap or view.open or view.task.dropped_at or view.task.run_id != asked.resume_run
                    or view.run.status != "completed"):
                raise _Refused(f"task {asked.retry} is not paused at its cap")
        elif asked.waited:
            if view.task.not_started != WAITING:
                raise _Refused(f"task {asked.retry} is not waiting any more")
        elif view.task.not_started == WAITING:
            raise _Refused(f"task {asked.retry} waits for other tasks and starts by itself when they are done")
        elif view.task.not_started == BLOCKED:
            raise _Refused(
                f"task {asked.retry} was not started because a task it waited for did not finish. Give its work out as "
                "a new task"
            )
        elif view.task.not_started == DROPPED:
            raise _Refused(
                f"task {asked.retry} was dropped: {_drop_reason(view.task)}, and the owner's request for it is "
                "withdrawn. Give its work out as a new task"
            )
        elif view.task.not_started != ("found_twice" if asked.approved else "found"):
            raise _Refused(f"task {asked.retry} will not be started: details were found in it twice. Find another way")
        return view.task.check_rounds + 1

    async def _limits(self, s: AsyncSession, row: GoalSession, goal: Goal, asked: Asked) -> tuple[list[TaskView], int]:
        """Every limit an assignment is held to, as of now; raises with the numbers. Asked once without a lock and once
        under the session's and the goal's."""
        if not worker_options.usable(self._settings):
            raise _Refused(worker_options.off_reason())
        if not getattr(self._settings, "stable_tool_set_enabled", False):
            raise _Refused("a member's tools depend on its frame on this server, so no task is given out")
        if row.ended_at is not None:
            raise _Refused(ENDED)
        if goal.state not in WRITABLE_STATES:
            raise _Refused(f"the goal is {goal.state}")
        if goal.pending_request in ("stop", "cancel"):
            raise _Refused("the owner has asked for this goal to stop")
        if "bash" in asked.tools:
            now = await s.scalar(select(func.clock_timestamp()))
            if (not server_work.current(goal) or not server_work.valid_tools(asked.tools, asked.help_id)
                    or asked.side != "out"
                    or commands.not_usable(goal, now=now, settings=self._settings) or not server_work.account()):
                raise _Refused(server_work.OFF)
            if (goal.server_access["memories"]
                    and server_work.provider_name(asked.model) not in goal.server_access["companies"]):
                raise _Refused("Choose an approved model company for this Server member.")
        if goal.sandbox_net == "off" and (asked.relay or any("-svc__" in name for name in asked.tools)):
            raise _Refused(sandbox.OFFLINE)
        if (why := self._box_refusal(goal, asked.tools)) is not None:
            raise _Refused(why)
        views = await tasks_of(s, self._agent_id, row.id)
        reviews = {v.task.n for v in views if v.task.purpose == "review"}
        named = reviews.intersection({asked.retry, asked.continues, *asked.after})
        if named:
            raise _Refused(f"task {min(named)} is a turn of the review. {REVIEW_ONLY}")
        seat = _seat(asked.member)
        theirs = [
            v
            for v in views
            if (v.task.run_id is not None or v.task.not_started == WAITING) and _seat(v.task.member) == seat
        ]
        other = {"out": "private", "private": "out"}.get(asked.side)
        if any(v.task.side == other and (other != "private" or v.read_private) for v in theirs):
            raise _Refused(
                f"{asked.member} has worked on the {'private side' if other == 'private' else 'side that goes online'} "
                "in this session. Use another member"
            )
        known = {v.task.n: v.task for v in views}
        if asked.retry in known and known[asked.retry].purpose != asked.purpose:
            raise _Refused(f"task {asked.retry} is a {known[asked.retry].purpose} task: a retry keeps its purpose")
        if asked.continues is not None and asked.continues not in known:
            raise _Refused(f"there is no task {asked.continues} in this session to continue")
        if asked.continues is not None and asked.retry is not None and asked.continues >= asked.retry:
            raise _Refused(f"task {asked.retry} can only continue a task that came before it")
        for d in asked.after:
            if d not in known:
                raise _Refused(f"there is no task {d} in this session to wait for")
            if asked.out and known[d].side != "out":
                raise _Refused(f"task {d} does not go online, and a task that goes online waits only on such tasks")
        after = asked.after
        if asked.retry in known and (asked.waited or known[asked.retry].not_started not in (WAITING, BLOCKED, DROPPED)):
            after = known[asked.retry].after  # a retry of a waiting or blocked row is refused by ``_round``
        if asked.waited and tuple(after) != asked.waited:
            raise _Busy("the tasks it waits for have changed")
        stopped, pending = waits_on(views, after, accept_partial=asked.accept_partial)
        if stopped is not None:
            advice = ""
            if source := known.get(asked.retry or asked.continues):
                advice = review_flow.TaskHistory(views).way_out(source, review_flow.enabled(self._settings))
            raise _Refused(f"{stopped}, so no task can wait for it{advice}")
        if pending and asked.waited:
            raise _Busy("the tasks it waits for are not done")
        working = next((v for v in theirs if v.open), None)
        if working is not None and not pending:  # a task that waits needs its member only when it starts
            raise _Busy(f"{asked.member} is still on task {working.task.n}")
        # A waiting task's own cap is held back already: it is not asked for twice when it starts.
        own = [v for v in views if not (asked.waited and v.task.n == asked.retry)]
        n = await self._numbers(s, row, goal, own)
        if asked.token_cap is not None:
            ceiling = min(2_000_000, goal.task_token_cap * self._settings.team_task_cap_ceiling_x)
            if type(asked.token_cap) is not int or not 20_000 <= asked.token_cap <= ceiling:
                if not (asked.waited or asked.approved):
                    raise _Refused(f"token_cap must be a whole number between 20,000 and {ceiling:,}")
            n = replace(n, needed=asked.token_cap)
        # This turn is not counted yet. A waiting task (rounds 0) is refused only before a session's close: no turn runs
        # once the turns are used up (``continuation.gate``, budget_turns), so none would read its result.
        if n.turns + asked.rounds >= goal.planning_rounds:
            raise _Refused(LAST_ROUND)
        if len(n.open_members) >= goal.team_size and not pending:
            raise _Busy(f"{len(n.open_members)} of {goal.team_size} members are working. Wait for a result")
        if asked.retry is None and n.tasks >= goal.tasks_per_session:
            raise _Refused(f"{n.tasks} of {goal.tasks_per_session} tasks of this session are given out")
        reserve = n.review if asked.purpose == "build" else 0
        useful = max(20_000, (n.needed + 1) // 2)
        day_left = _day_room(goal, n.day_left, reserve)
        cap = min(n.needed, n.left - reserve, day_left, n.goal_left - reserve)
        minimum = n.needed if asked.waited or asked.approved else useful
        if cap < minimum:
            if asked.waited and cap >= useful:
                raise _Busy("too few tokens remain for the agreed allowance. Wait for another result")
            if n.goal_left - reserve < minimum:
                raise _TotalShort(
                    f"{max(0, n.goal_left):,} of {goal.total_budget:,} tokens of the goal are left, {n.needed:,} needed"
                    f" plus {reserve:,} for review"
                )
            shortage = _NextDay if day_left < minimum else _NextSession
            raise shortage(
                f"{max(0, n.left):,} of {goal.session_budget:,} tokens of this session are left, {n.needed:,} needed"
                f" ({max(0, n.day_left):,} left today, {reserve:,} kept for review)"
            )
        # Also a waiting task: it waits on (``_Busy``), and the driver tries it once more before its session closes.
        if n.pending >= MAX_PENDING - int(self._settings.goals_queue_headroom):
            raise _Busy("the queue is full. Wait for a result, or end this step")
        return views, cap

    async def _numbers(self, s: AsyncSession, row: GoalSession, goal: Goal, views: list[TaskView]) -> Numbers:
        left, goal_left, day_left = await _budgets(s, row, goal, views)
        pending = await s.scalar(
            select(func.count()).where(Subtask.agent_id == self._agent_id, Subtask.status == "pending")
        )
        limits = await continuation.root_limits(s, self._agent_id, row.root_id, settings=self._settings)
        return Numbers(
            left=left,
            needed=int(goal.task_token_cap),
            goal_left=goal_left,
            day_left=day_left,
            review=review_reserve(self._settings, goal),
            open_members=tuple(v.task.member for v in views if v.open and v.task.purpose != "review"),
            tasks=sum(
                1 for v in views if v.task.purpose != "review"
                and (v.task.run_id is not None or v.task.not_started not in (BLOCKED, DROPPED))
            ),
            pending=int(pending or 0),
            turns=limits.turns,
        )

    # ---- the texts ---------------------------------------------------------------------------------------------

    async def _bind_artifacts(self, asked: Asked, after: Sequence[int] | None) -> Asked:
        """The files a connected service member may send, read and hashed now. With ``after``, the tasks it waits for,
        they are read as it starts (``_start``), for those tasks may not have written them yet: here only where each
        comes from is checked, one of those tasks or an online task of this goal that ran."""
        if not asked.artifact_paths:
            return asked
        waited = {(self._ref.root_id, d) for d in after or ()}
        others = [path for path in asked.artifact_paths if team_task.artifact_owner(path) not in waited]
        async with self._db.session() as s:
            await check_artifact_sources(s, self._agent_id, self._ref.goal_id, others)
        if after is not None:
            return asked
        files = await asyncio.to_thread(team_task.bind_artifacts, asked.artifact_paths, self._settings.workspace_dir)
        return replace(asked, artifacts=files)

    async def _bind_started(
        self, s: AsyncSession, goal: Goal, asked: Asked, task: TeamTask, digests: list[str]
    ) -> Asked:
        """A task whose files were left to its start, with them read and hashed, and its row bound to them."""
        try:
            await check_artifact_sources(s, self._agent_id, self._ref.goal_id, asked.artifact_paths)
            files = await asyncio.to_thread(
                team_task.bind_artifacts, asked.artifact_paths, self._settings.workspace_dir
            )
        except team_task.PathRefused as refused:
            raise _Refused(f"a file it is to send could not be read as it started: {refused}") from None
        self._no_secret(asked, [a.path for a in files])  # a folder's files are named only now
        asked = replace(asked, artifacts=files)
        task.inputs = [
            *(item for item in task.inputs if item.get("kind") != "artifact"),
            *_artifact_items(asked),
        ]
        task.text_hash = self._digest(goal, asked, digests)
        return asked

    async def _inputs_allowed(self, asked: Asked, attachments: Sequence[str]) -> None:
        """A task that sends things out is given files of the folders of such tasks of this goal only (the rule of
        ``read_goal_file``): another one's prompt can hold stored memory, whatever its tools, and a connected service's
        member reads the owner's account. A folder of a task that is not known counts as another one's. A file in no
        task's folder is given only from the coordinator's own session folder, the goal's ``attachments`` or a folder
        the owner lists and that is in no closed folder (``team_task.may_go_out``)."""
        if not asked.out:
            return
        for path in asked.inputs:
            owner = team_task.task_of_path(path, self._settings.workspace_dir)
            # In no task's folder: the coordinator's own notes, a file attached to this goal, or one of a folder the
            # owner lists (owner's decisions 2026-12-09 and 2026-12-10); the list is read now.
            if owner is None:
                if not team_task.may_go_out(
                    path,
                    self._settings.workspace_dir,
                    self._ref.root_id,
                    attachments,
                    self._settings.team_shareable_folders,
                    self._settings.team_closed_folders,
                ):
                    raise _Refused(
                        f"the input {path[:120]!r} is in no folder an online task may be given a file of: its "
                        "session's notes, a file attached to the goal or a folder the owner lists. To give it, attach "
                        "the file to the goal, or ask the owner to list its folder on the Team tab"
                    )
                continue
            if self._settings.team_online_shared_mode == "on" and team_task.shared_side_of(
                path, self._settings.workspace_dir
            ) == (self._ref.root_id, "out"):
                continue  # the folder this session's online members share, by the owner's switch
            root_id, n = owner
            found = None
            if root_id is not None and n is not None:
                async with self._db.session() as s:
                    found = (
                        await s.execute(
                            select(TeamTask.side, TeamTask.tools).where(
                                TeamTask.agent_id == self._agent_id,
                                TeamTask.goal_id == self._ref.goal_id,
                                TeamTask.root_id == root_id,
                                TeamTask.n == n,
                                TeamTask.run_id.is_not(None),  # a task that never ran has nothing to read
                            )
                        )
                    ).first()
            if found is None or found.side != "out" or any(worker_options.reach(t)[0] for t in found.tools):
                raise _Refused(
                    f"the input {path[:120]!r} is a file of a task of another goal, or of one that does not go online "
                    "or reads private things. Put the part it needs in the brief, where it is checked"
                )

    def _no_secret(self, asked: Asked, inputs: list[str]) -> None:
        fields = {
            "member": asked.member,
            "title": asked.title,
            "brief": asked.brief,
            "done_when": asked.done_when,
            "justify": asked.justify or "",
        }
        fields |= {f"input {k}": text for k, text in enumerate(inputs, start=1)}
        for name, text in fields.items():
            if (found := secret_found(text, locate=True)) is not None:
                logger.info("F124: %s of a task holds what looks like a password or a key: %s", name.split()[0], found)
                raise _Refused(
                    f"{name} holds what looks like a password or a key; a task is never given one. It holds {found}. "
                    "Name a variable as $NAME, never its value; give a provider job by its handle from team_status"
                )

    async def _gated(self, asked: Asked) -> Asked:
        """The assignment the spawn gate lets through, with what the gate adds to its text kept apart as guidance; a
        task that goes online has none."""
        text = self._text_of(asked)
        rejection, gated = await gate_subtask_task(self._heart, text)
        if rejection is not None:
            reason = str(rejection).rstrip(".")
            if asked.approved:
                reason = f"{CENSOR_FINAL} {reason.removeprefix(CENSOR_REJECTION)}"
            raise _Refused(reason)
        if not gated.startswith(text):
            raise _Refused("the guidance of a censor could not be added to this task")
        return asked if asked.out else replace(asked, guidance=gated[len(text) :].strip())

    @staticmethod
    def _text_of(asked: Asked) -> str:
        return task_text(member=asked.member, title=asked.title, brief=asked.brief, done_when=asked.done_when)

    def _digest(self, goal: Goal, asked: Asked, digests: list[str]) -> str:
        role_id, role_version = asked.role
        return brief_judge.text_hash(
            goal_title=goal.title,
            goal_done_when=goal.done_when,
            brief=asked.brief,
            title=asked.title,
            done_when=asked.done_when,
            member=asked.member,
            tools=asked.bound,
            role_id=role_id,
            role_version=role_version,
            model=asked.model,
            input_digests=[
                *digests,
                *(a.binding() for a in asked.artifacts),
                # Files left to the task's start: their names until then, their bytes from then (``_bind_started``).
                *(() if asked.artifacts else (f"artifact-path:{path}" for path in asked.artifact_paths)),
                *([asked.relay.digest_field()] if asked.relay else []),
            ],
        )

    # ---- the check ---------------------------------------------------------------------------------------------

    async def _checked(
        self, goal: Goal, asked: Asked, files: tuple[team_task.InputFile, ...], digest: str, round_n: int
    ) -> brief_judge.BriefVerdict | None:
        """The verdict on an assignment whose tools send things out: clean or found; None when the owner's setting
        starts such tasks without a check. Anything else raises: nothing is started without an answer."""
        mode = getattr(self._settings, "brief_check_mode", "refuse")
        if mode == "skip":
            return None
        if mode != "check":
            raise _Refused(CHECK_OFF)
        model = self._settings.brief_check_model
        findings = select(func.count()).where(
            TeamCheck.agent_id == self._agent_id,
            TeamCheck.session_id == self._ref.session_id,
            TeamCheck.result == "found",
            ~TeamCheck.text_hash.startswith("correction:"),
        )
        # Only a finding allows another round. Each recorded retry therefore replaces one earlier finding,
        # whether the new verdict was clean or found. An interrupted retry earns no credit.
        replaced = select(func.coalesce(func.sum(TeamTask.check_rounds - 1), 0)).where(
            TeamTask.agent_id == self._agent_id, TeamTask.session_id == self._ref.session_id, TeamTask.check_rounds > 1
        )
        async with self._db.session() as s:
            standing = (await s.execute(select(findings.scalar_subquery() - replaced.scalar_subquery()))).scalar_one()
        if standing >= FOUND_PER_SESSION:
            raise _Refused(f"{standing} briefs still have findings in this session. No online checks are left")
        base = {
            "agent_id": self._agent_id,
            "goal_id": goal.id,
            "session_id": self._ref.session_id,
            "text_hash": digest,
            "round": round_n,
            "model": model,
            "version": instructions.BRIEF_INSTRUCTION_VERSION,
            "result": "unavailable",
        }
        if self._deadline - self._clock() < CHECK_SECONDS:
            raise _Refused(NO_TIME)
        check_id = await self._reserved(base)
        verdict = await brief_judge.check_brief(
            self._client,
            model,
            brief_judge.BriefPayload(
                goal_title=goal.title,
                goal_done_when=goal.done_when,
                member=asked.member,
                title=asked.title,
                done_when=asked.done_when,
                brief=asked.brief,
                files=[*(file.text for file in files), *asked.artifact_paths],
                justify=asked.justify,
                public_facts=self._settings.team_public_facts,
            ),
        )
        # A check whose details are all soft started its task: stored clean, it is no finding of the session's limit.
        result = "clean" if verdict.result == "found" and not verdict.blocks else verdict.result
        async with self._db.session() as s:
            await s.execute(
                update(TeamCheck)
                .where(TeamCheck.id == check_id)
                .values(
                    result=result,
                    found=len(verdict.details),
                    reason=verdict.reason,
                    tokens_in=verdict.tokens_in,
                    tokens_out=verdict.tokens_out,
                    calls=verdict.calls,
                    latency_ms=verdict.latency_ms,
                )
            )
            await s.commit()
        await self._log_check(check_id, asked, verdict)
        if verdict.result == "unavailable":
            raise _Refused(NO_ANSWER)
        return verdict

    async def _reserved(self, base: dict[str, Any]) -> uuid.UUID:
        """The row of a check that is about to be made, within the day's limit: with the most it can send, so a call
        that is cut off is counted high, never low. The limit is all sessions' together, so the day's total is read and
        the row written under one lock of the agent, let go by the commit before the call. The lock is taken last, after
        the two rows' key locks: whoever has it waits for no row."""
        async with self._db.session() as s:
            await self._key_locks(s)
            lock = func.hashtextextended(f"team-checks:{self._agent_id}", 0)
            await s.execute(select(func.pg_advisory_xact_lock(lock)))
            now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
            day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            today = await s.scalar(
                select(func.coalesce(func.sum(TeamCheck.calls), 0)).where(
                    TeamCheck.agent_id == self._agent_id, TeamCheck.at >= day
                )
            )
            full = int(today or 0) + brief_judge.MAX_REQUESTS > int(self._settings.brief_checks_per_day)
            check_id = uuid.uuid4()
            s.add(
                TeamCheck(
                    **base,
                    id=check_id,
                    at=now,
                    reason="day_limit" if full else "error",
                    calls=0 if full else brief_judge.MAX_REQUESTS,
                )
            )
            await s.commit()
        if full:
            raise _Refused(DAY_LIMIT)
        return check_id

    async def _key_locks(self, s: AsyncSession) -> None:
        """The key locks an insert of a check or of its line takes by its foreign keys, in the order every other writer
        takes the two rows: the session, then the goal."""
        for model, key in ((GoalSession, self._ref.session_id), (Goal, self._ref.goal_id)):
            row = select(model.id).where(model.id == key)
            await s.execute(row.with_for_update(read=True, key_share=True))

    async def _log_check(self, check_id: uuid.UUID, asked: Asked, verdict: brief_judge.BriefVerdict) -> None:
        """The check's line of the team's log. Best effort: an assignment does not depend on it."""
        said = {"clean": "Nothing the task does not need.", "unavailable": "No answer."}.get(verdict.result)
        if verdict.details:
            said = "\n".join(f"{f'[{d.kind}] ' if d.kind else ''}{d.quote!r}: {d.why}" for d in verdict.details)
            if not verdict.blocks:
                said = f"Noted, the task starts:\n{said}"
        try:
            async with self._db.session() as s:
                await self._key_locks(s)
                s.add(
                    TeamMessage(
                        agent_id=self._agent_id,
                        goal_id=self._ref.goal_id,
                        session_id=self._ref.session_id,
                        at=(await s.execute(select(func.clock_timestamp()))).scalar_one(),
                        sender="Check",
                        recipient="Coordinator",
                        kind="check",
                        body=redact_output(f"{asked.member}, {asked.title}: {said}")[:LOG_CHARS],
                        source_key=f"check:{check_id}",
                    )
                )
                await s.commit()
        except Exception as exc:
            logger.warning("F124: the log line of a check was not written (%s)", type(exc).__name__)

    async def _not_started(
        self, asked: Asked, digest: str, digests: list[str], round_n: int, verdict: brief_judge.BriefVerdict
    ) -> str:
        """The task the check found details in: a row with no run, which may be tried once more."""
        async with self._db.session() as s:
            row, goal = await self._locked(s)
            repeated = await self._repeated(s, asked)
            if repeated is not None:
                return repeated
            views, _ = await self._limits(s, row, goal, asked)
            self._round(views, asked)
            task = self._task_row(views, asked, digest, digests, goal)
            task.not_started = "found" if round_n < ROUNDS else "found_twice"
            task.check_rounds = round_n
            if asked.retry is None:
                s.add(task)
            n, left = task.n, self._next_round(task)
            web = WEB_TOOLS.intersection(asked.tools)
            remaining = tuple(name for name in asked.tools if name not in web)
            if (task.not_started == "found_twice" and web and not asked.help_id
                    and server_work.provider_name(asked.model) in (goal.memory_companies or ())
                    and side_of(remaining) != "out"):
                task.selection = {**(task.selection or {}), "web_choice": True}
                left = (
                    f"This can start now without web access. Give it out again without {', '.join(sorted(web))} "
                    f"as a new task for the same member (tools: {', '.join(remaining)}), "
                    f"or repeat it unchanged with task={n} to ask the owner."
                )
            await s.commit()
        if asked.retry is None:
            self._position += 1
        # The quotes come after the first line, which is all that is kept of this answer in the record of calls.
        # Each with its kind and whether it stops the task, so the coordinator sees which ones to take out.
        soft = instructions.BRIEF_SOFT_KINDS
        lines = (
            f"- {d.quote!r} ({d.kind or 'no kind'}, {'noted' if d.kind in soft else 'blocks'}): {d.why}"
            for d in verdict.details
        )
        quotes = data_lines("\n".join(lines))
        return (
            f"Task {n} was not started: the check found details it does not need. {left}\n"
            f"What the check found. {IS_DATA}\n{quotes}"
        )

    # ---- the start ---------------------------------------------------------------------------------------------

    async def _locked(self, s: AsyncSession) -> tuple[GoalSession, Goal]:
        """The session row, then the goal row, each ``FOR UPDATE``: the order the driver's close takes them."""
        rows = []
        for model, key in ((GoalSession, self._ref.session_id), (Goal, self._ref.goal_id)):
            query = select(model).where(model.id == key, model.agent_id == self._agent_id).with_for_update()
            rows.append((await s.execute(query.execution_options(populate_existing=True))).scalar_one_or_none())
        if rows[0] is None or rows[1] is None:
            raise _Refused("this goal or its session is gone")
        return rows[0], rows[1]

    @staticmethod
    def _relay_row(asked: Asked) -> dict[str, str] | None:
        if asked.relay is None:
            return None
        data = {"name": asked.relay.name, "revision": asked.relay.revision}
        if asked.relay.job_handle:
            data["job_handle"] = str(asked.relay.job_handle)
        return data

    def _task_row(self, views: list[TaskView], asked: Asked, digest: str, digests: list[str], goal: Goal) -> TeamTask:
        """The row of an assignment: a new one, or the one a retry is for with the new texts, its old ones kept."""
        texts: dict[str, Any] = {
            "member": asked.member,
            "side": asked.side,
            "title": asked.title,
            "brief": asked.brief,
            "done_when": asked.done_when,
            "persona_id": None if asked.persona is None else asked.persona.id,
            "persona_name": None if asked.persona is None else asked.persona.name,
            "persona_version": None if asked.persona is None else asked.persona.version,
            "model": asked.model,
            "difficulty": asked.difficulty,
            "model_source": asked.model_source,
            "selection": asked.selection,
            "model_policy": None if asked.difficulty is None else worker_options.DIFFICULTY_POLICY,
            "tools": list(asked.tools),
            "help_id": asked.help_id,
            "server_run": (
                {"generation": goal.server_access["generation"], "outside": bool(self._outside)}
                if "bash" in asked.tools else None
            ),
            "relay": self._relay_row(asked),
            "inputs": [
                *({"path": p, "digest": d} for p, d in zip(asked.inputs, digests, strict=True)),
                *_artifact_items(asked),
            ],
            "continues_n": asked.continues,
            "token_cap": int(asked.token_cap or goal.task_token_cap),
            "text_hash": digest,
        }
        if asked.retry is None:
            return TeamTask(
                id=uuid.uuid4(),
                purpose=asked.purpose,
                agent_id=self._agent_id,
                goal_id=self._ref.goal_id,
                session_id=self._ref.session_id,
                root_id=self._ref.root_id,
                n=max((v.task.n for v in views), default=0) + 1,
                assign_key=self._assignment_key(asked.redo_of),
                after=list(asked.after),
                **texts,
            )
        task = next(v.task for v in views if v.task.n == asked.retry)
        if asked.approved or asked.waited:
            return task
        earlier = {
            name: getattr(task, name) for name in ("member", "title", "brief", "done_when", "tools", "inputs", "side")
        }
        names = ("model", "difficulty", "model_source", "model_policy", "selection")
        chosen = {name: getattr(task, name) for name in names}
        task.rounds = [*task.rounds, {**earlier, **chosen, "at": task.round_at.isoformat()}]
        for name, value in texts.items():
            setattr(task, name, value)
        task.round_at = task.updated_at = datetime.now(tz=task.round_at.tzinfo)
        return task

    async def _parent(self, s: AsyncSession) -> uuid.UUID:
        """The intention this turn decides, the deepest of those its claim holds; the root without one."""
        if self._parent_id is not None:
            return self._parent_id
        query = (
            select(Intention.id)
            .where(
                Intention.agent_id == self._agent_id,
                Intention.root_id == self._ref.root_id,
                Intention.state == continuation.STATE_DECIDING,
            )
            .order_by(Intention.depth.desc(), Intention.created_at.desc())
            .limit(1)
        )
        return (await s.execute(query)).scalar_one_or_none() or self._ref.root_id

    async def _start(
        self, goal: Goal, asked: Asked, files: tuple[team_task.InputFile, ...], digest: str, *, checked: bool
    ) -> str:
        settings = self._settings
        if asked.relay is not None:
            await team_task.current_relay(asked.relay)
        digests = [file.digest for file in files]
        try:
            async with self._db.session() as s:
                row, goal = await self._locked(s)
                repeated = await self._repeated(s, asked)
                if repeated is not None:
                    return repeated
                if self._digest(goal, asked, digests) != digest:
                    raise _Refused("the goal's texts changed meanwhile")
                views, cap = await self._limits(s, row, goal, asked)
                reduced = cap < (asked.token_cap or goal.task_token_cap)
                asked = replace(asked, token_cap=cap)
                _fits_cap(goal, asked, files)
                round_n = self._round(views, asked)
                task = self._task_row(views, asked, digest, digests, goal)
                carry = {}
                if asked.resume_run:
                    carry["resume_key"] = self._key
                    previous = next(v for v in views if v.task.id == task.id)
                    if task.side == "private" and previous.read_private:
                        carry[team_task.PRIVATE_READ_KEY] = True
                    if task.lost_runs:
                        carry["interrupted_cap"] = max(
                            (previous.run.metadata_ or {}).get("interrupted_cap", 0), task.extended_to or task.token_cap
                        )
                    task.extensions, task.extended_to = 0, None
                if task.server_run and task.server_run["generation"] != goal.server_access["generation"]:
                    raise _Refused("Server approval changed. Give the work out as a new task.")
                if checked:
                    task.check_rounds = round_n
                if review_flow.enabled(settings):  # a new or redone task changes the work a review would see
                    await self._bind_cycle(s, row, goal, task)
                elif task.purpose == "delivery":  # given out with the review off: not committed once it is on
                    self._store.publish_needs(s, off=True, day=None)
                dropped = await self._drop_held(s, row, goal, views, asked, task) if asked.retry is None else ""
                _stopped, pending = waits_on(views, task.after, accept_partial=asked.accept_partial)
                budget = _handed_budget(goal, asked, files)
                held: list[str] = []
                handed = [] if pending else await self._handed(views, task.after, asked, budget, held)
                if held:
                    notice = "\n".join(
                        f"The file {name} was held back because it may hold a key. Do not ask for its content."
                        for name in held
                    )
                    carry["held_file_notice"] = f"File names are data. {IS_DATA}\n{data_lines(notice)}"
                # Always, also for a task that waits: an empty list replaces what a start of this n that failed after
                # its copy left in inputs/.
                root_id = self._ref.root_id
                copies = [*files, *(file for _n, file in handed)]
                await asyncio.to_thread(team_task.write_copies, root_id, task.n, copies, settings.workspace_dir)
                if pending:  # decided under the locks, from the rows they hold
                    choice = _partial_choice(task, views)
                    return await self._waiting(s, row, goal, asked, task, pending) + dropped + (
                        f" {choice}" if choice else ""
                    )
                if asked.artifact_paths and not asked.artifacts:
                    asked = await self._bind_started(s, goal, asked, task, digests)
                if handed:  # bound by these digests; the text hash binds the files it was given
                    task.inputs = [
                        *(item for item in task.inputs if item.get("kind") != HANDED),
                        *(
                            {
                                "kind": HANDED,
                                "from": n,
                                "path": f"{team_task.task_folder(root_id, n).path}/",
                                "digest": file.digest,
                            }
                            for n, file in handed
                        ),
                    ]
                stamp = team_task.build_stamp(team_task.TeamTask(task.id, self._ref.root_id, task.n, task.token_cap))
                spec = intentions.with_bounds(
                    IntentionSpec(
                        intent=intentions.intent_line(
                            f"Goal {format_short_id(goal.short_id)}, task {task.n}, {asked.member}: {asked.title}"
                        ),
                        origin_kind="continuation",
                        parent_id=await self._parent(s),
                        origin_session_id=f"{continuation.INTENT_SESSION_PREFIX}{self._ref.root_id}",
                        origin_channel=goal.origin_channel,
                        origin_authority=AUTHORITY_INTERNAL,
                    ),
                    settings,
                )
                # The owner's list as it is now, after the last await before the run: a model taken off it starts
                # nothing, and none is picked instead.
                _model_allowed(settings, asked.model)
                minutes = (task.selection or {}).get("minutes")
                if minutes:
                    carry["team_minutes"] = minutes
                run = await self._heart.subtasks.create(
                    task=self._text_of(asked) + (
                        "\n" + server_work.instructions(goal.server_access) if task.server_run else ""
                    ),
                    priority="low",
                    timeout=minutes * 60 if minutes else min(
                        settings.subtask_default_timeout
                        if BOX_TOOLS.isdisjoint(asked.tools)
                        else team_task.BOX_SECONDS,
                        settings.subtask_max_timeout,
                    ),
                    notify=False,
                    model=asked.model,
                    metadata={
                        **worker_options.build_stamp(asked.persona, asked.tools),
                        **stamp,
                        **({team_task.PRIVATE_READ_KEY: False} if asked.side == "private" else {}),
                        **carry,
                        **({"reduced_allowance": True} if reduced else {}),
                        **({team_task.GUIDANCE_KEY: asked.guidance} if asked.guidance else {}),
                        **(
                            {team_task.SHARED_OUT_KEY: True}
                            if asked.out and settings.team_online_shared_mode == "on"
                            else {}
                        ),
                        "max_attempts": 1,
                    },
                    # The tasks and the rounds of a session are this tool's limits, not the settings' of a chain.
                    intention=replace(spec, limits=None),
                    session=s,
                )
                task.run_id, task.not_started = run.id, None
                if task.help_id:
                    from nous.goals.assistance import started

                    await started(s, task)
                if asked.retry is None:
                    s.add(task)
                if goal.team_formation == "formed":
                    self._store.add_journal_row(
                        s,
                        goal.id,
                        "state",
                        f"Assigned task {task.n} to {asked.member}: {asked.title}",
                        actor="chain",
                        session_n=row.n,
                        evidence=[f"subtask:{run.id}"],
                    )
                numbers = await self._after(s, row, goal)
                await self._still_today(s)
                n, run_id = task.n, run.id
                if asked.out:  # before the commit: cut off in it, the turn is marked
                    self._outside.set()
                try:
                    view = getattr(self, "grant_view", None)
                    if task.help_id and view:
                        async with view.publishing(s, root_id):
                            await s.commit()
                    else:
                        await s.commit()
                finally:  # and the mark of a turn that began meanwhile (GoalChain.start_task)
                    if asked.out:
                        self._outside.set()
        except SubtaskQueueFull:
            raise _Busy("the queue is full. Wait for a result, or end this step") from None
        except intentions.IntentionRootClosed:
            raise _Refused("this work was cancelled or has ended") from None
        if asked.retry is None:
            self._position += 1
        if asked.waited and not asked.accept_partial:
            self.started_by_itself += 1
        else:
            self.gave_out += 1
        writes = team_task.task_folder if BOX_TOOLS.isdisjoint(asked.tools) else team_task.notes_folder
        folder = writes(self._ref.root_id, n).path
        return (
            f"Task {n} was given to {asked.member} and is queued (run {run_id}). It writes in {folder}/. {numbers}"
            f"{dropped}" + (f" Allowance reduced to {cap:,} tokens." if reduced else "")
        )

    async def _still_today(self, s: AsyncSession) -> None:
        """After an assignment's last read, before its commit: a delivery task bound to a PASS of a goal that runs
        every day is refused, nothing written, once that day is over, and one given out with the review off once it
        is on (``GoalStore.publish_check``)."""
        try:
            await self._store.publish_check(s)
        except FinishMoved as moved:
            raise _Refused(f"deliver after the review passes: {moved}") from None

    async def _bind_cycle(self, s: AsyncSession, row: GoalSession, goal: Goal, task: TeamTask) -> None:
        """Under the session's and the goal's locks: ``task`` joins the goal's review cycle. A build task changes the
        work, so a candidate frozen or passed before it no longer counts; a delivery task is refused until the
        review passed and leaves the reviewed work as it is."""
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        cycle = await review_flow.ensure_cycle(
            s, self._settings, self._store, goal, row, opened_by="assignment", now=now
        )
        if task.purpose == "delivery":  # at its start too, when it waited: the pass must still be this work's
            passed, why = await review_flow.current_pass(s, self._settings, goal, row)
            if passed is None:
                raise _Refused(f"deliver after the review passes: {why}")
            task.cycle_n = passed.cycle_n
            # The day the PASS was checked for, checked again with a fresh clock before the commit (``_still_today``).
            day = review_flow.applicable_day(self._settings, goal, row, now)
            self._store.publish_needs(s, off=False, day=day)
            return
        if cycle is None:
            return
        _confirmed(cycle)
        task.cycle_n = cycle.n
        await review_flow.bump_rev(s, cycle, now)

    # ---- task_drop ---------------------------------------------------------------------------------------------

    async def task_drop(self, **kwargs: Any) -> tuple[str, bool]:
        try:
            return await self._task_drop(kwargs), False
        except _REFUSALS as refused:
            return f"Error: {_why_refused(refused)}. Nothing was dropped.", True
        except Exception as exc:
            logger.warning("review: task_drop failed: %s", _trace(exc))
            return FAILED.format(tool="task_drop").replace("started", "dropped"), True
        finally:
            await self._after_drop()

    async def _task_drop(self, kwargs: dict[str, Any]) -> str:
        """Under the session's, the goal's and the cycle's locks: a build task of the current review cycle that ended
        without its work is dropped by the lead, which changes the cycle's work once (``bump_rev``), with a journal
        line. Only while the review is on: off, nothing needs it."""
        if not review_flow.enabled(self._settings):
            raise _Refused("the owner has the review switched off: nothing waits on a task that failed")
        number, session_n = kwargs.get("task"), kwargs.get("session")
        if not all(type(x) is int and x >= 1 for x in (number, 1 if session_n is None else session_n)):
            raise _Refused("task (and session, if given) must be positive numbers")
        why = kwargs.get("why")
        if not isinstance(why, str) or not why.strip() or len(why) > DROP_WHY_MAX:
            raise _Refused(f"why is required, at most {DROP_WHY_MAX} characters")
        if (found := secret_found(why)) is not None:
            raise _Refused(f"why holds what looks like a password or a key, {found}")
        async with self._db.session() as s:
            row, goal = await self._locked(s)
            if not row.team:
                raise _Refused("only the lead of a team drops its tasks")
            _runs(row, goal)
            now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
            before = await review_flow.current_cycle(s, self._agent_id, goal.id)
            before_key = None if before is None else (before.n, before.rev)
            # The cycle of this session's day, with the builds no cycle holds yet: yesterday's work is not this one's.
            cycle = await review_flow.ensure_cycle(
                s, self._settings, self._store, goal, row, opened_by="task_drop", now=now
            )
            if cycle is None or not cycle.current:
                raise _Refused("this session's day is over: the next session goes on")
            if cycle.state == "held":
                raise _Refused(review_flow.HELD_FOR_OWNER)
            session_n = row.n if session_n is None else session_n
            found_task = next(
                (
                    (n, view)
                    for n, view in await review_flow.cycle_tasks(s, cycle)
                    if (n, view.task.n) == (session_n, number)
                ),
                None,
            )
            name = f"task {number}" if session_n == row.n else f"task {number} of session {session_n}"
            if found_task is None:
                raise _Refused(f"{name} is not a build task of this goal's work under review")
            task, state = found_task[1].task, found_task[1].state
            if review_flow.dropped(task):
                return f"{name.capitalize()} is dropped already."
            stopped = task.not_started in review_flow.STOPPED
            if not (state in review_flow.ENDED_RUNS or task.not_started == BLOCKED or stopped):
                raise _Refused(f"{name} is {state}: only a task that ended without its work can be dropped")
            if not review_flow.enabled(self._settings):  # switched off while this call waited for the locks
                raise _Refused("the owner has the review switched off: nothing waits on a task that failed")
            if stopped:
                await continuation._lock_root(s, self._agent_id, task.root_id)
                task.not_started = DROPPED
                await self._withdraw(s, task)
            task.dropped_at, task.dropped_why, task.updated_at = now, why.strip(), now
            if (cycle.n, cycle.rev) == before_key:  # else taking in the unbound builds just changed the work
                await review_flow.bump_rev(s, cycle, now)
            self._store.add_journal_row(
                s,
                goal.id,
                "state",
                f"The lead dropped {name} ({task.title[:120]}): {why.strip()}",
                actor="chain",
                session_n=row.n,
            )
            await s.commit()
        return f"{name.capitalize()} is dropped: it no longer keeps the work from being ready for review."

    # ---- ready_for_review --------------------------------------------------------------------------------------

    async def ready_for_review(self, **kwargs: Any) -> tuple[str, bool]:
        try:
            return await self._ready_for_review(kwargs), False
        except (*_REFUSALS, review_flow.NotReady, review.ReviewRefused) as refused:
            return f"Error: {_why_refused(refused)}. Nothing was frozen.", True
        except Exception as exc:
            logger.warning("review: ready_for_review failed: %s", _trace(exc))
            return FAILED.format(tool="ready_for_review").replace("started", "frozen"), True

    async def _ready_for_review(self, kwargs: dict[str, Any]) -> str:
        """Freeze the finished work of the goal's review cycle as its next candidate, queued for review. Read under
        the locks, frozen outside them, then checked again under them before anything is written."""
        settings = self._settings
        if not review_flow.enabled(settings):
            raise _Refused("the owner has the review switched off: deliver and claim done as before")
        summary = kwargs.get("summary")
        summary = review.report_body(summary if isinstance(summary, str) else "")
        if (found := secret_found(summary)) is not None:
            raise _Refused(f"the summary holds what looks like a password or a key, {found}")
        outputs = kwargs.get("outputs") or []
        if (
            not isinstance(outputs, list)
            or not all(isinstance(o, str) for o in outputs)
            or len(outputs) > review_flow.OUTPUTS_MAX
            or len(set(outputs)) != len(outputs)
        ):
            raise _Refused(f"outputs must be a list of at most {review_flow.OUTPUTS_MAX} different paths")
        async with self._db.session() as s:
            row, goal = await self._locked(s)
            if not row.team:
                raise _Refused("only the lead of a team reviews its work")
            _runs(row, goal)
            commits = review_flow.commits_of(kwargs.get("commits"), goal)
            now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
            cycle = await review_flow.ensure_cycle(
                s, settings, self._store, goal, row, opened_by="ready_for_review", now=now
            )
            if cycle is None or not cycle.current:
                raise _Refused("this session's day is over: the next session goes on")
            if cycle.state == "held":
                raise _Refused(review_flow.HELD_FOR_OWNER)
            _confirmed(cycle)
            tasks = await review_flow.cycle_tasks(s, cycle)
            self._unready(tasks, row.n)
            n, rev, version, criteria = cycle.n, cycle.rev, cycle.version, review_flow.intent_hash(goal)
            work, keys = review_flow.work_hash(tasks), review_flow.work_keys(tasks)
            made_by = review_flow.producers(tasks)
            listed = review_flow.attachment_list(goal)  # the owner's files: part of what the review judges against
            await s.commit()  # a new cycle and the tasks it took in
        review_id, goal_id = uuid.uuid4(), self._ref.goal_id
        try:
            items = await asyncio.to_thread(
                review_flow.freeze, settings.workspace_dir, outputs, made_by, goal_id, review_id
            )
            limit = int(settings.goal_attachments_total_mb) * 1024 * 1024  # the owner's own, not the outputs' 64 MB
            attached_items, attached = await asyncio.to_thread(
                review_flow.freeze_attachments, settings.workspace_dir, listed, goal_id, review_id, limit
            )
            hashes = {i.name: i.sha256 for i in items}
            manifest = (settings.workspace_dir, outputs, made_by)
            moved = await asyncio.to_thread(review_flow.files_changed, *manifest, hashes)
            if moved is not None:  # written to while it was copied
                raise _Refused(f"the work changed while it was frozen ({moved}): call ready_for_review again")
            digest = review_flow.candidate_digest(items, summary, commits, criteria, outputs, attached)
            async with self._db.session() as s:
                row, goal = await self._locked(s)
                cycle = await review_flow.current_cycle(s, self._agent_id, goal_id)
                latest = None if cycle is None else await review_flow.latest_review(s, cycle)
                same = (
                    cycle is not None
                    and latest is not None
                    and latest.state not in ("stale", "invalid")  # invalid: ended unjudged, never an answer
                    and (latest.digest, latest.rev) == (digest, cycle.rev)
                )
                # another freeze, a verdict or new work came first: never stale the winner
                raced = cycle is not None and (cycle.n, cycle.version) != (n, version)
                if raced and not same:
                    raise _Refused("the work changed while it was frozen: call ready_for_review again")
                self._still_ready(settings, row, goal, cycle, criteria)
                review_flow.commits_of(kwargs.get("commits"), goal)  # its repositories are still the goal's
                if review_flow.attachment_list(goal) != listed:
                    raise _Refused("the goal's files changed while the work was frozen: call ready_for_review again")
                assert cycle is not None
                tasks = await review_flow.cycle_tasks(s, cycle)
                self._unready(tasks, row.n)
                now_work = review_flow.work_hash(tasks)
                # The same candidate is answered only while its work, its files and its copies are all still current;
                # else a stale pass would send the lead between delivery and ready for good.
                if (
                    same
                    and latest is not None
                    and latest.request.get("work") == now_work
                    and await review_flow.stale_reason(s, settings, latest, goal, cycle) is None
                ):
                    said = f"Candidate {latest.generation} of this work {REVIEW_SAYS.get(latest.state, 'is held')}."
                    await s.rollback()  # nothing written: the locks go before the copies are removed, off the loop
                    await asyncio.to_thread(review_flow.drop_snapshot, settings.workspace_dir, goal_id, review_id)
                    return said
                if raced:
                    raise _Refused("the work changed while it was frozen: call ready_for_review again")
                if now_work != work:
                    raise _Refused("a task of the work ran again while it was frozen: call ready_for_review again")
                copies = {i.name: i.snapshot_path for i in items}
                if (moved := await asyncio.to_thread(review_flow.files_changed, *manifest, hashes, copies)) is not None:
                    raise _Refused(f"the work changed while it was frozen ({moved}): call ready_for_review again")
                copied = {i.name: i.snapshot_path for i in attached_items}
                moved = await asyncio.to_thread(
                    review_flow.attachments_changed, settings.workspace_dir, attached, copied
                )
                if moved is not None:
                    raise _Refused(
                        f"the goal's files changed while they were frozen ({moved}): call ready_for_review again"
                    )
                failed = await review_flow.failures(s, cycle)
                if failed >= 2:
                    raise _Refused("this work failed two reviews and waits for the owner")
                await review_flow.stale_live(s, cycle)
                fix = await review_runs.fix_check_at_freeze(s, cycle, criteria, attached)
                generation = 1 if latest is None else latest.generation + 1
                now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
                request = {
                    "summary": summary,
                    "outputs": outputs,
                    "commits": commits,
                    "intent": review_flow.intent(goal),
                    "session_n": row.n,
                    "work": work,
                    "work_keys": keys,
                    "attachments": attached,  # [] too: a file attached later makes this candidate stale
                    "reader": review_runs.READER,  # an approval needs what it was shown (review_runs.reading_checked)
                }
                if fix is not None:  # a check of the fixes to the review that had findings (review_runs.fix_basis)
                    request["fix_check"] = fix
                s.add(
                    GoalReview(
                        id=review_id,
                        agent_id=self._agent_id,
                        goal_id=goal_id,
                        cycle_n=n,
                        round=failed + 1,
                        generation=generation,
                        request=request,
                        request_hash=review_flow._sha(request),
                        criteria_rev=criteria,
                        requirements=[],
                        cases=[],
                        digest=digest,
                        rev=rev,
                        state="queued",
                        frozen_at=now,
                    )
                )
                await s.flush()
                await review_runs.watch(s, settings, goal, row, review_id)
                s.add_all(review_flow.item_rows(self._agent_id, review_id, [*items, *attached_items], attached))
                cycle.version += 1
                cycle.updated_at = now
                self._store.add_journal_row(
                    s,
                    goal_id,
                    "state",
                    f"Work ready for review: candidate {generation} of cycle {n}, {len(items)} files, "
                    f"{len(commits)} commits",
                    actor="chain",
                    session_n=row.n,
                )
                await s.commit()
        except BaseException:
            await asyncio.to_thread(review_flow.drop_snapshot, settings.workspace_dir, goal_id, review_id)
            raise
        try:  # the reviewer starts now; else the driver's next tick starts it
            said = await review_runs.advance(self._db, settings, self._heart, self._store, goal_id) or ""
        except Exception as exc:
            logger.warning("review: the reviewer of %s did not start now: %s", review_id, _trace(exc))
            said = ""
        if said.startswith("Review deferred"):
            return said
        if said.startswith("held"):
            return (
                f"Candidate {generation} is frozen, but its review cannot run: "
                f"{review_runs.HOLD_WORDS.get(said.split(': ', 1)[-1], 'see the journal')}. The goal waits for the "
                "owner. Do not claim done."
            )
        checks = f", a check of the fixes to candidate {fix['generation']}" if fix is not None else ""
        return (
            f"Candidate {generation} is frozen ({len(items)} files, {len(commits)} commits) and queued for an "
            f"independent review by the reviewer and the critic{checks}; its result comes back to you. Until it "
            "passes, a done_claim is refused, and a task given out meanwhile makes it stale."
            + (
                " Its commits are checked on the code host first: one that was not pushed comes back as a finding "
                "(push the work branch, not a merge, then call ready_for_review again). Deliver only after the pass."
                if commits
                else ""
            )
        )

    @staticmethod
    def _unready(tasks: Sequence[tuple[int, TaskView]], session_n: int) -> None:
        if problems := review_flow.unready(tasks, session_n):
            raise _Refused(
                "the work is not finished: "
                + "; ".join(problems[:10])
                + ". Wait for the results, give the work out again, or redo a task with continues, then call "
                "ready_for_review again"
            )

    @staticmethod
    def _still_ready(settings: Any, row: GoalSession, goal: Goal, cycle: GoalReviewCycle | None, criteria: str) -> None:
        """Under the locks again, after the copy: everything the first look checked still holds."""
        if not review_flow.enabled(settings):
            raise _Refused("the owner switched the review off meanwhile: deliver and claim done as before")
        _runs(row, goal)
        if cycle is None or not cycle.current:
            raise _Refused("the review cycle moved on while the work was frozen: call ready_for_review again")
        if cycle.state == "held":
            raise _Refused(review_flow.HELD_FOR_OWNER)
        _confirmed(cycle)
        if review_flow.intent_hash(goal) != criteria:
            raise _Refused("the goal's words changed while the work was frozen: call ready_for_review again")

    async def _drop_held(
        self, s: AsyncSession, row: GoalSession, goal: Goal, views: list[TaskView], asked: Asked, new: TeamTask
    ) -> str:
        """Under the session's and the goal's locks, in the transaction of the assignment: each task of this session
        that the check stopped twice and that the member of ``new`` holds is dropped, and the owner's request for it
        is withdrawn, whatever its state: staged (so it is never written), or pending (cancelled, as an ended root's
        is). What the answer adds, "" for none."""
        held = [
            v.task for v in views if v.task.not_started == "found_twice" and _seat(v.task.member) == _seat(asked.member)
        ]
        said = []
        if (
            held
        ):  # the owner's decision and a cancel take the root, then the proposal; so does this, and so does the start
            await continuation._lock_root(s, self._agent_id, self._ref.root_id)
        for old in held:
            old.not_started = DROPPED
            await self._withdraw(s, old)
            said.append(
                f"Task {old.n} (held for the owner) was dropped: its member {old.member} was given task {new.n}; the "
                "owner's request is withdrawn."
            )
            logger.info("F124: task %s of a session was dropped, its member was given task %s", old.n, new.n)
            s.add(
                TeamMessage(
                    agent_id=self._agent_id,
                    goal_id=goal.id,
                    session_id=row.id,
                    at=(await s.execute(select(func.clock_timestamp()))).scalar_one(),
                    sender="Nous",
                    recipient="Coordinator",
                    kind="note",
                    body=f"Task {old.n} ({old.title}) was held for the owner and is dropped: {old.member} was given "
                    f"task {new.n}. The owner's request is withdrawn.",
                    source_key=f"dropped:{old.id}",
                )
            )
            if goal.team_formation == "formed":
                self._store.add_journal_row(
                    s,
                    goal.id,
                    "state",
                    f"Dropped task {old.n}, held for the owner: {old.member} was given task {new.n}",
                    actor="chain",
                    session_n=row.n,
                )
        return "".join(f" {line}" for line in said)

    async def _withdraw(self, s: AsyncSession, task: TeamTask) -> None:
        """End the owner's request for ``task`` (``TASK_START``, by its number and text hash) with one conditional
        UPDATE per state, after the caller took the task's root (the order the owner's
        decision, a cancel and the subtask's own start take: root, then the proposal's row). A
        decision racing with this one reads the row's state under its own lock after it: one of them wins. A staged
        request never reaches ``publish_staged``; a pending one is settled after the commit (``_after_drop``). An
        approved one is left: its start is refused (``_start_asked``)."""
        now = datetime.now(tz=UTC)
        mine = (
            IntentionProposal.agent_id == self._agent_id,
            IntentionProposal.root_id == task.root_id,
            IntentionProposal.tool == continuation.TASK_START,
            IntentionProposal.arguments["task"].astext == str(task.n),
            IntentionProposal.arguments["text_hash"].astext == task.text_hash,
        )
        for state, by in (
            (continuation.PROPOSAL_STAGED, {}),
            (continuation.PROPOSAL_PENDING, {"decided_by": "system"}),
        ):
            moved = await s.execute(
                update(IntentionProposal)
                .where(*mine, IntentionProposal.state == state)
                .values(
                    state=continuation.PROPOSAL_CANCELLED, updated_at=now, **({"decided_at": now} if by else {}), **by
                )
                .returning(IntentionProposal.id)
                .execution_options(synchronize_session=False)
            )
            self._withdrawing += [(pid, state == continuation.PROPOSAL_PENDING) for pid in moved.scalars()]

    async def _after_drop(self) -> None:
        """After the drop commits: tell what the withdrawn requests were waiting on, outside its locks. A
        pending one is settled as an ended root's is (the intention that asked is told, its arrival may wake), in the
        order the owner's decision takes: the root first. A staged one is only listed in ``withdrawn``. A row still
        not cancelled (the assignment did not commit) is left alone. Never raises: the sweep wakes the arrival."""
        if not self._withdrawing:
            return
        done, self._withdrawing = self._withdrawing, []
        try:
            async with self._db.session() as s:
                for pid, was_pending in done:
                    row = await continuation._load_proposal(s, self._agent_id, pid, lock=False)
                    if row is None or row.state != continuation.PROPOSAL_CANCELLED:
                        continue
                    if not was_pending:
                        self.withdrawn.append(pid)
                        continue
                    await continuation._lock_root(s, self._agent_id, row.root_id)
                    row = await continuation._load_proposal(s, self._agent_id, pid, lock=True)
                    await continuation._settle_proposal(
                        s,
                        self._agent_id,
                        row,
                        continuation.PROPOSAL_CANCELLED,
                        settings=self._settings,
                        now=datetime.now(tz=UTC),
                    )
                await s.commit()
        except Exception as exc:
            logger.warning("F124: a withdrawn request was not settled (%s)", type(exc).__name__)

    async def _waiting(
        self, s: AsyncSession, row: GoalSession, goal: Goal, asked: Asked, task: TeamTask, pending: list[int]
    ) -> str:
        """Write ``task`` as waiting for ``pending``, with no run, and commit: ``start_ready`` starts it."""
        task.not_started = WAITING
        if asked.retry is None:
            s.add(task)
        numbers = await self._after(s, row, goal)
        await self._still_today(s)
        n = task.n
        await s.commit()
        if asked.retry is None:
            self._position += 1
        self.gave_out += 1
        waits = f"task {pending[0]}" if len(pending) == 1 else f"tasks {', '.join(map(str, pending))}"
        return (
            f"Task {n} was given to {asked.member} and waits for {waits}: it starts by itself when they are done, "
            f"and it is not started if one of them fails. {numbers}"
        )

    async def _handed(
        self, views: list[TaskView], after: Sequence[int], asked: Asked, budget: int, held: list[str]
    ) -> list[tuple[int, team_task.InputFile]]:
        """What each task of ``after``, all done, hands on to the task that waited for them, by its number: an equal
        share each (``team_task.outputs_of``). A task that goes online is handed nothing of a task that is not done or
        whose folder ``read_goal_file`` would not read to it. Raises when what one wrote seems to hold a secret.
        ``budget``: the characters all of them may hand on (``_handed_budget``)."""
        by_n = {view.task.n: view for view in views}
        sources = list(after)
        if asked.resume_run:
            sources.append(asked.retry)
        prior = by_n.get(asked.continues)
        if (prior and prior.run and prior.task.n not in sources and prior.task.side == asked.side
                and prior.run.final_outcome == "incomplete_blocked" and not prior.task.server_run
                and (not asked.out or shares(prior.task.side, prior.task.tools))):
            sources.append(prior.task.n)
        chars, lines = (limit // max(1, len(sources)) for limit in (budget, team_task.INPUTS_LINES_MAX))
        handed = []
        kept = False
        refused_source = None

        def accept(name: str, text: str) -> bool:
            nonlocal kept, refused_source
            if holds_secret(name) or holds_secret(text):
                refused_source = d
                if len(held) < team_task.FILES_SHOWN:
                    held.append(f"{redact_output(name)[:120]!r} from task {d}")
                return False
            if text.strip():
                kept = True
            return True

        for d in sources:
            view = by_n[d]
            if d not in after:
                report = view.run.report_jsonb or {}
                limit = min(chars, self._settings.result_inbox_body_max_chars)
                partial = team_handoff.summary(report, limit) if report.get("status") else view.run.result or ""
                text = f"Prior work on task {d}: {view.task.brief[:600]}\n{partial[:limit]}"
                if secret_found(text) is None:
                    handed += [(d, file) for file in team_task.handed_files(text, d, chars, lines)]
                continue
            partial = asked.accept_partial and view.partial
            if view.task.run_id is None or view.run is None or (view.state != DONE and not partial):
                continue
            if asked.out and (view.task.side != "out" or any(worker_options.reach(t)[0] for t in view.task.tools)):
                continue
            report = view.run.result or ""
            if partial:
                saved = view.run.report_jsonb
                missing = saved.get("unchecked") or saved.get("questions") or saved.get("blocked_reason")
                report = (
                    f"Task {d} is partial. Missing: {missing or 'not specified in the report'}.\n"
                    f"{report or saved['summary']}"
                )
            text = await asyncio.to_thread(
                team_task.outputs_of, self._settings.workspace_dir, self._ref.root_id, d, report, chars,
                accept=accept,
            )
            if (found := secret_found(text)) is not None:  # before the cut: a secret the cut splits would slip by
                logger.info("F124: what task %s wrote holds what looks like a password or a key: %s", d, found)
                raise _Refused(
                    f"what task {d} wrote holds what looks like a password or a key, {found}, so it is not handed on"
                )
            handed += [(d, file) for file in team_task.handed_files(text, d, chars, lines)]
        if held and not kept:
            raise _Refused(
                f"what task {refused_source} wrote holds what looks like a password or a key. No usable file remains"
            )
        return handed

    async def _after(self, s: AsyncSession, row: GoalSession, goal: Goal) -> str:
        await s.flush()
        views = await tasks_of(s, self._agent_id, row.id)
        return self._say_left(goal, await self._numbers(s, row, goal, views))

    @staticmethod
    def _say_left(goal: Goal, n: Numbers) -> str:
        left = min(min(n.left, n.goal_left) - n.review, _day_room(goal, n.day_left, n.review))
        return (
            f"Left in this session: {max(0, left):,} tokens for tasks ({n.needed:,} each), "
            f"{max(0, goal.tasks_per_session - n.tasks)} of {goal.tasks_per_session} tasks, "
            f"{max(0, goal.planning_rounds - n.turns - 1)} of {goal.planning_rounds} planning rounds, "
            f"{max(0, goal.team_size - len(n.open_members))} of {goal.team_size} members free."
        )

    # ---- a task the check stopped twice ------------------------------------------------------------------------

    async def _ask_about_stopped(self) -> str:
        """Ask the owner about each task of the session the check stopped twice, unless they were asked: what the answer
        of the tool then adds, "" for none. One that a yes could not start now is not asked about, and the answer says
        why; nor is one whose request fails: the next call tries again."""
        if self.ask_owner is None:
            return ""
        try:
            async with self._db.session() as s:
                stopped = await self._stopped(s)
        except Exception as exc:
            logger.warning("F124: the stopped tasks were not read (%s)", type(exc).__name__)
            return ""
        return "".join([f"\n{await self._ask_about(task, why, found)}" for task, why, found in stopped])

    async def _ask_about(self, task: TeamTask, why: str, found: int) -> str:
        labels = [tool_label(name) for name in task.tools]
        more = [f"and {len(labels) - MAY_USE_SHOWN} more"] if len(labels) > MAY_USE_SHOWN else []
        arguments = {
            "task": task.n,
            "title": task.title,
            "member": task.member,
            "may_use": [*labels[:MAY_USE_SHOWN], *more],
            "found": found,
            "text_hash": task.text_hash,
        }
        try:
            await self._judged(task, rounds=2)  # the turn that asks is one, the one that is told of the yes another
            await self.ask_owner(arguments, why)
        except (*_REFUSALS, continuation.ProposalRefused) as refused:
            return NOT_ASKED.format(n=task.n, why=_why_refused(refused))
        except Exception as exc:
            logger.warning("F124: the owner was not asked about a stopped task (%s)", type(exc).__name__)
            return NOT_ASKED.format(n=task.n, why="it failed")
        self._asked_about.add(task.id)
        return (
            f"The owner is asked whether to start task {task.n} as it is: end this step with decision='ask'. Other "
            "members go on meanwhile."
        )

    async def _stopped(self, s: AsyncSession) -> list[tuple[TeamTask, str, int]]:
        """Tasks that can still be put to the owner, with the findings to show. A temporary start failure permits
        another request. A censor veto keeps the failed attempt final for that task and text hash."""
        was_asked = (
            select(IntentionProposal.id)
            .where(
                IntentionProposal.agent_id == self._agent_id,
                IntentionProposal.root_id == self._ref.root_id,
                IntentionProposal.tool == continuation.TASK_START,
                IntentionProposal.arguments["task"].astext == cast(TeamTask.n, Text),
                IntentionProposal.arguments["text_hash"].astext == TeamTask.text_hash,
                IntentionProposal.arrival_id.is_not(None),
                or_(
                    IntentionProposal.state != continuation.PROPOSAL_FAILED,
                    IntentionProposal.error.startswith(f"Error: {CENSOR_FINAL}"),
                    # Failed starts recorded before the shorter veto prefix was introduced.
                    IntentionProposal.error.startswith(f"Error: {CENSOR_REJECTION}"),
                ),
            )
            .exists()
        )
        tasks = await s.execute(
            select(TeamTask)
            .where(
                TeamTask.agent_id == self._agent_id,
                TeamTask.session_id == self._ref.session_id,
                TeamTask.not_started == "found_twice",
                TeamTask.id.not_in(self._asked_about),
                ~was_asked,
            )
            .order_by(TeamTask.n)
        )
        return [
            (task, *await self._why(s, task))
            for task in tasks.scalars()
            if not (task.selection or {}).get("web_choice")
        ]

    async def _why(self, s: AsyncSession, task: TeamTask) -> tuple[str, int]:
        """What the check found in ``task`` as it stands, from its line of the log, cut to what a request holds; and how
        many details."""
        query = (
            select(TeamCheck.id, TeamCheck.found)
            .where(
                TeamCheck.agent_id == self._agent_id,
                TeamCheck.session_id == self._ref.session_id,
                TeamCheck.text_hash == task.text_hash,
                TeamCheck.result == "found",
            )
            .order_by(TeamCheck.at.desc())
            .limit(1)
        )
        check = (await s.execute(query)).first()
        body = await s.scalar(
            select(TeamMessage.body).where(
                TeamMessage.agent_id == self._agent_id,
                TeamMessage.source_key == f"check:{None if check is None else check.id}",
            )
        )
        found = (body or "").removeprefix(f"{task.member}, {task.title}: ").strip() or "What it found is not kept."
        shown = continuation.clip_shown(found, continuation.PROPOSAL_RATIONALE_MAX_CHARS, marker="\u2026")
        return shown, 0 if check is None else int(check.found or 0)

    async def start_asked(self, arguments: Mapping[str, Any]) -> tuple[str, bool]:
        """Start the task the owner said yes to, and whether it was started. The task by its number and its text's
        hash; every limit, its tools, its role and its files are asked again, and nothing is checked for details. After
        an error the run is looked up before anything is said. Raises StartInDoubt when that cannot be."""
        try:
            text, is_error = await self._answered(self._start_asked(arguments))
        except Exception as exc:
            logger.warning("F124: the start of an asked task failed: %s", _trace(exc))
        else:
            return text, not is_error
        try:
            async with self._db.session() as s:
                await self._locked(s)  # a commit that is still on its way holds these rows
                task = await self._task(s, arguments.get("task"))
                run_id = None if task is None else task.run_id
        except Exception:
            raise StartInDoubt from None
        if run_id is None:
            return START_FAILED, False
        self._outside.set()
        return f"Task {task.n} was given to {task.member} and is queued (run {run_id}).", True

    async def _task(self, s: AsyncSession, n: Any) -> TeamTask | None:
        """The task of this session with the number ``n``."""
        if type(n) is not int:
            return None
        query = select(TeamTask).where(
            TeamTask.agent_id == self._agent_id, TeamTask.session_id == self._ref.session_id, TeamTask.n == n
        )
        return (await s.execute(query)).scalar_one_or_none()

    async def _start_asked(self, arguments: Mapping[str, Any]) -> str:
        async with self._db.session() as s:
            task = await self._task(s, arguments.get("task"))
        if task is None or task.text_hash != arguments.get("text_hash"):
            raise _Refused("the task is not the one that was asked about")
        if task.not_started == DROPPED:
            raise _Refused(
                f"task {task.n} was dropped, so the owner's yes does not start it: {_drop_reason(task)}, "
                "and the request is withdrawn. Give its work out as a new task"
            )
        if task.not_started != "found_twice":
            raise _Refused(f"task {task.n} is not one the check stopped twice any more")
        goal, asked, files = await self._judged(task)
        asked = await self._gated(asked)
        return await self._start(goal, asked, files, task.text_hash, checked=False)

    async def _judged(
        self, task: TeamTask, *, rounds: int = 1, waited: bool = False, resume_run: uuid.UUID | None = None,
        accept_partial: bool = False,
    ) -> tuple[Goal, Asked, tuple[team_task.InputFile, ...]]:
        """A stopped task as a yes would start it now, or a ``waited`` one as it starts; raises when it would not: its
        tools, its model, its role, the limits of the session, and its texts, files and goal, which are those it was
        checked with."""
        # A waiting task starting by itself is no planning round: its turn is not counted either (``planning`` false).
        asked = replace(
            await self._stood(task), rounds=0 if waited and not accept_partial else rounds, approved=not waited,
            waited=tuple(task.after) if waited else (), resume_run=resume_run, accept_partial=accept_partial,
        )
        goal, _round = await self._first_look(asked)
        later = any(item.get("kind") == "artifact" and "digest" not in item for item in task.inputs)
        asked = await self._bind_artifacts(asked, tuple(task.after) if later else None)
        box = not BOX_TOOLS.isdisjoint(asked.tools)
        files = await asyncio.to_thread(team_task.read_inputs, asked.inputs, self._settings, _attached(goal), box=box)
        await self._inputs_allowed(asked, _attached(goal))  # the owner's list may have changed since
        if self._digest(goal, asked, [file.digest for file in files]) != task.text_hash:
            raise _Refused("its text, its files, the goal, or what it may use changed since it was checked")
        return goal, asked, files

    async def _stood(self, task: TeamTask) -> Asked:
        """A task as it stands, if its tools, its model and its role may still be given."""
        settings = self._settings
        connected = [name for name in task.tools if name.startswith(MCP_TOOL_PREFIX)]
        rest = tuple(name for name in task.tools if name not in connected)
        if not (task.server_run and rest == server_work.TOOLS):
            await self._tools_allowed(rest)
        tokens = await self._connected(connected, () if task.server_run and task.help_id else rest) if connected else {}
        _model_allowed(settings, task.model)  # a model taken off the list since blocks it: none is picked instead
        persona = None
        if task.persona_id is not None:
            if settings.worker_personas.get(str(task.persona_id)) != task.persona_version:
                raise _Refused("its role is no longer approved at that version")
            persona = await worker_options.load_persona(self._heart, task.persona_id, task.persona_version)
            if team.private_skill(persona.name, settings.team_private_skills):  # listed since: told as at task_assign
                raise worker_options.WorkerOptionsError(f"persona {persona.name[:80]!r}: no active skill has this name")
        relay = team_task.RelayBinding.from_row(task.relay)
        if relay is not None:
            await team_task.current_relay(relay)
        return Asked(
            relay=relay,
            purpose=task.purpose,
            member=task.member,
            title=task.title,
            brief=task.brief,
            done_when=task.done_when,
            tools=tuple(task.tools),
            side=task.side,
            model=task.model,
            token_cap=task.token_cap,
            difficulty=task.difficulty,
            model_source=task.model_source,
            selection=task.selection,
            persona=persona,
            inputs=tuple(item["path"] for item in task.inputs if "kind" not in item),
            artifact_paths=tuple(item["path"] for item in task.inputs if item.get("kind") == "artifact"),
            continues=task.continues_n,
            retry=task.n,
            justify=None,
            tokens=tokens,
            approved=True,
        )

    @property
    def only_auto_started(self) -> bool:
        """Waiting tasks started by themselves in this turn and the coordinator gave out none: not a planning round."""
        return self.started_by_itself > 0 and self.gave_out == 0

    # ---- tasks that wait on tasks ------------------------------------------------------------------------------

    async def start_ready(self) -> str:
        """As a decision turn of the coordinator begins: start each waiting task whose tasks are all done, in their
        order, every limit asked again; block each one that a task it waits on will never be done for, or whose start
        is refused for good. A refusal a result can lift (``_Busy``) leaves it waiting. What it did, as lines for the
        turn's prompt; "" for nothing. Never raises."""
        said: list[str] = []
        try:
            async with self._db.session() as s:
                numbers = (
                    (
                        await s.execute(
                            select(TeamTask.n)
                            .where(
                                TeamTask.agent_id == self._agent_id,
                                TeamTask.session_id == self._ref.session_id,
                                TeamTask.not_started == WAITING,
                            )
                            .order_by(TeamTask.n)
                        )
                    )
                    .scalars()
                    .all()
                )
        except Exception as exc:
            logger.warning("F124: the waiting tasks were not read: %s", _trace(exc))
            return ""
        for n in numbers:
            try:
                line = await self._start_waiting(n)
            except Exception as exc:  # it goes on waiting, and the next turn tries again
                logger.warning("F124: waiting task %s was not started: %s", n, _trace(exc))
                continue
            if line:
                said.append(line)
        if not said:
            return ""
        lines = "\n".join(said)
        return f"\nTasks that waited for other tasks, as this turn began:\n{lines}\nteam_status shows them all."

    async def _partial(self, kwargs: dict[str, Any]) -> str:
        """Decide the existing wait. The lead cannot edit a checked assignment in this call."""
        n, choice = _number(kwargs, "task"), kwargs["partial"]
        allowed = {"task", "partial", "after"} if choice == "wait" else {"task", "partial"}
        if not n or choice not in ("start", "wait", "drop") or kwargs.keys() != allowed:
            raise _Refused("give task and partial only, adding after=[follow-up number] for wait. "
                           "Give a changed brief as a new task so it is checked again")
        async with self._db.session() as s:
            row, goal = await self._locked(s)
            _runs(row, goal)
            views = await tasks_of(s, self._agent_id, row.id)
            by_n = {v.task.n: v for v in views}
            view = by_n.get(n)
            if not view or view.task.not_started != WAITING or view.task.purpose == "review":
                raise _Refused(f"task {n} is not a waiting assignment")
            task = view.task
            partial = {i for i in task.after if by_n[i].partial}
            if not partial or waits_on(views, task.after)[0]:
                raise _Refused(f"task {n} has no partial result it can use")
            if choice == "wait":
                after = kwargs["after"]
                if not isinstance(after, list) or len(after) != 1 or type(after[0]) is not int:
                    raise _Refused("give one follow-up task number in after")
                target = by_n.get(after[0])
                if after[0] in task.after:
                    raise _Refused("choose a follow-up outside the current inputs")
                if not target or target.task.purpose == "review" or not review_flow.usable(target):
                    raise _Refused("choose a follow-up that is running, waiting or done in this session")
                if task.side == "out" and target.task.side != "out":
                    raise _Refused("a task that goes online waits only on tasks that go online")
                # The follow-up can be newer than the waiting task. Never introduce a cycle.
                pending, seen = list(after), set()
                while pending:
                    i = pending.pop()
                    if i == n:
                        raise _Refused("the follow-up would make this task wait on itself")
                    if i not in seen:
                        seen.add(i)
                        pending.extend(by_n[i].task.after)
                task.after = list(dict.fromkeys(after[0] if i in partial else i for i in task.after))
                said = f"Task {n} now waits for {_task_names(task.after)}."
            elif choice == "drop":
                # As for task_drop on blocked work. DROPPED would count a refusal by the brief check.
                task.not_started = BLOCKED
                task.dropped_at = datetime.now(UTC)
                task.dropped_why = "The lead declined the partial work."
                said = f"Task {n} was dropped. Its place is free."
            if choice != "start":
                if task.purpose == "build" and review_flow.enabled(self._settings):
                    await self._bind_cycle(s, row, goal, task)
                task.updated_at = datetime.now(UTC)
                await s.commit()
                return said
        goal, asked, files = await self._judged(task, waited=True, accept_partial=True)
        started = await self._start(goal, await self._gated(asked), files, task.text_hash, checked=False)
        return f"{started} Using partial work from {_task_names(sorted(partial))}."

    async def _start_waiting(self, n: int) -> str:
        """Start or block the waiting task ``n`` if its tasks allow; what to say of it, "" for nothing."""
        async with self._db.session() as s:
            views = await tasks_of(s, self._agent_id, self._ref.session_id)
        task = next(v.task for v in views if v.task.n == n)
        stopped, pending = waits_on(views, task.after)
        if stopped is None:
            if pending:
                return _partial_choice(task, views)
            try:
                goal, asked, files = await self._judged(task, waited=True)
                asked = await self._gated(asked)
                await self._start(goal, asked, files, task.text_hash, checked=False)
            # When no result of its session is still to come, the driver tries it once more before the session closes.
            except _Busy as busy:  # a result may lift it: it stays waiting, and the coordinator is told why
                return f"Task {n} ({task.member}) is ready but waits: {_why_refused(busy)}."
            except _REFUSALS as refused:
                stopped = _why_refused(refused)
            else:
                return f"Task {n} ({task.member}) was started: the tasks it waited for are done."
        if not await self._block(task):
            return ""
        return f"Task {n} ({task.member}) will not be started: {stopped}."

    async def _block(self, task: TeamTask) -> bool:
        """Mark a waiting task blocked, if it still waits; whether it did."""
        async with self._db.session() as s:
            done = await s.execute(
                update(TeamTask)
                .where(TeamTask.id == task.id, TeamTask.not_started == WAITING, TeamTask.after == task.after)
                .values(not_started=BLOCKED, updated_at=func.clock_timestamp())
            )
            await s.commit()
        return bool(done.rowcount)

    # ---- team_status -------------------------------------------------------------------------------------------

    async def team_status(self, **_kwargs: Any) -> tuple[str, bool]:
        try:
            if "artifact_session" in _kwargs or "artifact_offset" in _kwargs:
                n = _kwargs.get("artifact_session")
                if type(n) is not int or not 1 <= n <= 2**31 - 1:
                    return "Choose a positive session number of this goal.", True
                offset = _kwargs.get("artifact_offset", 0)
                if type(offset) is not int or not 0 <= offset <= 2**31 - 1:
                    return "Choose a nonnegative artifact offset.", True
                return await self._artifact_status(n, offset), False
            return f"{await self._team_status()}{await self._ask_about_stopped()}", False
        except Exception as exc:
            logger.warning("F124: team_status failed: %s", _trace(exc))
            return "Error: team_status failed. Try once more.", True

    async def _artifact_status(self, number: int, offset: int) -> str:
        from nous.goals.team_outputs import output_page

        async with self._db.session() as s:
            tasks = (
                await s.execute(
                    select(TeamTask.root_id, TeamTask.n)
                    .join(GoalSession, TeamTask.session_id == GoalSession.id)
                    .where(
                        TeamTask.agent_id == self._agent_id,
                        TeamTask.goal_id == self._ref.goal_id,
                        GoalSession.n == number,
                        TeamTask.side == "out",
                        TeamTask.run_id.is_not(None),
                    )
                    .order_by(TeamTask.n)
                )
            ).all()
        try:
            names = await asyncio.to_thread(output_page, self._settings.workspace_dir, tasks, offset)
        except team_task.PathRefused as exc:
            return str(exc)
        if not names:
            return f"No eligible output files were found in session {number} of this goal."
        next_page = f" More paths: use artifact_offset={offset + 50}." if len(names) > 50 else ""
        shown = data_lines("\n".join(names[:50]))
        return f"Output paths available for task_assign.artifacts.{next_page} {IS_DATA}\n{shown}"

    def _sandbox_lines(self, goal: Goal) -> list[str]:
        """What this goal's sandbox has, for a goal that may use it: its repositories, and how many more its team may
        make."""
        own = sandbox.effective(self._settings, goal)
        if own.net == "off":
            return [sandbox.OFFLINE]
        left = sandbox.MADE_MAX - len(own.made)
        # Only where this turn's goal_plan offers new_repository (the relay's account known, among others).
        making = left > 0 and self._ref.may_make_repository and sandbox.may_make(self._settings, goal)
        if own.repositories:
            merge = ", ".join(own.merge) or "none"
            lines = [f"This goal's sandbox: repositories {', '.join(own.repositories)}; may merge in {merge}."]
        elif making:
            lines = [
                "This goal's sandbox has no repository yet. For a code deliverable, first reserve one with goal_plan "
                "new_repository (sent alone) and check its answer before giving out build tasks; box_keep is for "
                "release files and manifests, not for delivering code."
            ]
        else:
            lines = ["This goal's sandbox has no repository: deliver code as files in a task's out/ folder."]
        if making:
            more = f"The team may make {left} more repositories (goal_plan new_repository)."
            # The listed ones first; a reservation is checked the same way when none of them suits.
            suits = (
                " For a code deliverable, use a listed one where it suits; else reserve one alone and check its answer."
            )
            lines.append(f"{more}{suits}" if own.repositories else more)
        return lines

    async def _team_status(self) -> str:
        async with self._db.session() as s:
            row = await s.get(GoalSession, self._ref.session_id)
            goal = await s.get(Goal, self._ref.goal_id)
            if row is None or goal is None:
                return "This goal or its session is gone."
            views = await tasks_of(s, self._agent_id, row.id)
            left = self._say_left(goal, await self._numbers(s, row, goal, views))
            private = self._settings.team_private_skills  # never named to the coordinator, as a role either
            roles = [
                f"- {role['name']}: {' '.join(role['description'].split())[:140]}"
                for role in await team.role_rows(s, self._agent_id, self._settings.worker_personas)
                if role["approved_version"] is not None
                and role["problem"] is None
                and not team.private_skill(role["name"], private)
            ]
            skills, more = skill_lines(await team.skill_rows(s, self._agent_id, private))
        lines = ["No task has been given out in this session." if not views else "The tasks of this session:"]
        if goal.delivery_rule:
            step_id = goal.delivery_rule["step_id"]
            plan = goal.plan or []
            completed = {step["id"] for step in plan if step.get("status") == "closed"}
            waiting = sorted(delivery_step_ids(goal.delivery_rule, plan) - completed - {step_id})
            if waiting:
                lines.append(f"Delivery step {step_id} is waiting for {', '.join(waiting)}.")
        names: list[str] = []
        history = review_flow.TaskHistory(views)
        for view in views:
            task = view.task
            spent = "not known" if view.spent is None else f"{view.spent:,}"
            state = view.state
            if task.not_started == WAITING:
                state = waiting_words(views, task.after)
                if choice := _partial_choice(task, views):
                    state += ". " + choice
            elif task.not_started == BLOCKED and task.dropped_at is None:
                stopped = waits_on(views, task.after)[0] or "its start was refused when its tasks were done"
                state = f"not started: {stopped}"
            if view.partial_cap:
                state = team_task.PARTIAL_CAP
                if not task.dropped_at and not task.help_id:
                    state += f" (task_assign(resume={task.n}) to continue)"
            cap = task.extended_to or task.token_cap
            line = f"{task.n}. {task.title} ({task.member}): {state}, tokens {spent} of {cap:,}"
            if task.run_id is not None:
                line += f", run {task.run_id}"
            if view.run:
                run = view.run
                used = (run.completed_at or datetime.now(UTC)) - run.started_at if run.started_at else timedelta()
                line += f", time {max(0, used.total_seconds()) / 60:.1f} of {run.timeout_seconds / 60:g} min"
                if run.final_outcome == "timed_out":
                    line += " (time limit reached)"
                elif limit := (run.report_jsonb or {}).get("stopped_by"):
                    line += f" (limit reached: {limit})"
            elif minutes := (task.selection or {}).get("minutes"):
                line += f", time 0 of {minutes} min"
            if view.run and (view.run.report_jsonb or {}).get("status") == "question":
                question = view.run.report_jsonb.get("questions") or view.run.report_jsonb.get("blocked_reason", "")
                line += f". Has a question. Answer with continues={task.n} and brief. {IS_DATA}\n"
                line += data_lines(redact_output(question)[:500])
            if task.extensions:
                line += f" (extensions: {task.extensions})"
            if view.partial_cap and view.run:
                line += f"\n{IS_DATA}\n{data_lines(redact_output(view.run.result or ''))}"
            if view.run and (notice := (view.run.metadata_ or {}).get("held_file_notice")):
                line += f"\n{notice}"
            if task.continues_n is not None:
                line += f", continues task {task.continues_n}"
            if task.dropped_at is not None:
                line += ", dropped by you"
            if given := list(dict.fromkeys(str(item["from"]) for item in task.inputs if item.get("kind") == HANDED)):
                line += f", handed what task{'s' if len(given) > 1 else ''} {', '.join(given)} wrote"
            if task.not_started in review_flow.STOPPED and (history.dead_input(task) or history.newest_usable(task.n)):
                line += f". {history.unready_line(view, review_flow.enabled(self._settings))}"
            elif task.not_started in (*review_flow.STOPPED, DROPPED):
                line += f". {self._next_round(task)}"
            if view.state == "cancelled":
                line += ". No result comes for it"
            files = await asyncio.to_thread(task_files, self._settings.workspace_dir, self._ref.root_id, task.n)
            if files:
                names.append(f"Task {task.n}: {', '.join(files)}")
            lines.append(line)
        lines.append(left)
        if server_work.current(goal):
            lines += [server_work.GUIDE, server_work.instructions(goal.server_access)]
        if types := worker_options.member_types(self._settings):
            lines.append("Member types, for task_assign type (each: its tools, then what it is for):")
            for name, member_type in sorted(types.items()):
                line = f"- {name} ({', '.join(member_type['tools'])}): {member_type['about']}"
                if member_type.get("model"):  # it comes before difficulty's pick
                    line += f" Works with {member_type['model']}, whatever the difficulty."
                if self._box_refusal(goal, tuple(member_type["tools"])) is not None:
                    line += " Not usable for this goal: it needs the sandbox."
                lines.append(line)
        # The models task_assign takes (``_asked``): the owner's list as model_problem reads it, available models only.
        models = [m for m in worker_options.model_list(self._settings) if worker_options.configured(self._settings, m)]
        lines.append("Models a member may work with (each: its name, then what it is for):")
        lines += [f"- {m}: {note}" if (note := worker_options.MODEL_NOTES.get(m)) else f"- {m}" for m in models]
        picks = [(d, worker_options.model_for(self._settings, d)) for d in worker_options.DIFFICULTIES]
        if all(model for _d, model in picks):  # the same for each when the list has one known tier: shown as it is
            said = ", ".join(f"{d} gets {model}" for d, model in picks)
            lines.append(
                f"Rate each task's difficulty and normally leave model out: {said}. A model you name, or else the "
                "member type's model, comes first."
            )
        else:
            why = _no_pick(self._settings)
            lines.append(f"{why[0].upper()}{why[1:]}.")
        if roles:  # a skill's name and description are the skill's text
            lines += [
                f"Roles, for task_assign persona (each: its name, then what it is for). {IS_DATA}",
                data_lines("\n".join(roles)),
            ]
        if skills:  # a skill's name and description are the skill's text
            lines += [
                f"Skills every member can read, by name (each: its name, then what it is for). {IS_DATA}",
                data_lines("\n".join(skills)),
                *([f"...and {more} more; a member can list them all."] if more else []),
            ]
        _allowances, usable = await self._granted()
        if goal.sandbox_net == "off":
            usable = [name for name in usable if "-svc__" not in name]
        if usable:
            lines.append(f"{self._named(usable).removeprefix('. ')}.")
        if names and usable:
            lines.append(
                f"Use team_status(artifact_session={row.n}) for this session's assignable output paths, "
                "or give an earlier session number of this goal."
            )
        if self._box_refusal(goal, ("box_run",)) is None:
            lines += self._sandbox_lines(goal)
        if (goal.sandbox_net != "off" and self._box_refusal(goal, ("box_run",)) is None
                and (relays := await team_task.relay_credentials())):
            lines.append("Service relay names for task_assign with box_run: " + ", ".join(sorted(relays)))
            if any(getattr(relay, "job", None) is not None for relay in relays.values()):
                from nous.integrations.provider_jobs import list_jobs

                async with self._db.session() as session:
                    jobs = await list_jobs(session, self._agent_id, goal.id)
                for job in jobs:
                    current = relays.get(job["service"])
                    if current is not None and current.revision == job["revision"]:
                        lines.append(
                            f"Job {job['handle']} ({job['state']}) from run {job['run_id']}. "
                            f"Resume with relay {current.name} and job_handle."
                        )
        if names:  # a file's name is a member's text, and a member can go online
            lines += [f"The files they wrote. {IS_DATA}", data_lines("\n".join(names))]
        return "\n".join(lines)


def make_team_tools(tools: TeamTools) -> dict[str, tuple[dict[str, Any], Executor]]:
    """The turn's team tools in the ``extra_tools`` shape. While the owner has the sandbox on, task_assign says how a
    member gets it."""
    schema = TASK_ASSIGN_SCHEMA
    if tools.box_on:
        hint = BOX_HINT_REVIEW if review_flow.enabled(tools._settings) else BOX_HINT
        schema = {**schema, "description": f"{schema['description']} {hint}"}
    from nous.goals.assistance import SCHEMA

    made = {
        "ask_nous": (SCHEMA, tools.ask_nous),
        "task_assign": (schema, tools.task_assign),
        "team_status": (TEAM_STATUS_SCHEMA, tools.team_status),
    }
    if review_flow.enabled(tools._settings):
        made["ready_for_review"] = (READY_FOR_REVIEW_SCHEMA, tools.ready_for_review)
        made["task_drop"] = (TASK_DROP_SCHEMA, tools.task_drop)
    return made
