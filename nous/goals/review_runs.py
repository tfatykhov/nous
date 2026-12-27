"""The review of a frozen candidate, run by the harness: the reviewer (R) and the critic (C) of the owner's skill
``adversarial-review``, each turn a member run of its own (rules: ``review_judge``).

``advance`` is the one step, idempotent, called after ``ready_for_review`` and on each driver tick. It reads the last
turn without locks, checks it against the turns before it and the frozen copies, then takes the session's, the goal's
and the cycle's locks (that order), checks that nothing moved, and publishes: the turn, and the next role's task and
run, or the outcome. A role's run is a team task (``purpose`` review, member ``reviewer`` or ``critic``) with a
``continue`` intention under the session's root, so the session stays open while the review runs; its result is never
routed to the lead (``team_task.REVIEW_KEY``). An outcome is written into the last run's intention as one result in the
harness's words, which wakes the lead once.

A role sees two inputs and nothing else: INTENT (the goal's title, objective and done-when verbatim, with the one span
left out of scope, and the files the owner attached to the goal, frozen as ``ATTACHMENTS/<id>.<ext>``) and WHAT WAS
DONE (the lead's summary and the frozen files, by their original paths). It cites the frozen copies only
(``read_frozen``); read_goal_file reads a file of a team task by its path, as for a member, as context it cannot cite,
and an approval counts only once every frozen text was shown to the role whole and sent (``READER``). No team chat,
memory, rules,
guidance or handed-on files, and no command: the commits a candidate names are checked by the harness before the first
role starts (``collect``), and what git printed is frozen as one more file each, ``COMMITS/<n>-<owner>-<name>.txt``.
"""

from __future__ import annotations

import asyncio
import bisect
import hashlib
import itertools
import json
import logging
import mimetypes
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Text, and_, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from nous import team_task, worker_options
from nous.api.tool_classes import READ_GOAL_FILE, READ_SKILL
from nous.brain import continuation, intentions
from nous.brain.intentions import AUTHORITY_INTERNAL, IntentionSpec
from nous.goals import owner_message, pacing, review, review_flow, review_judge
from nous.goals.attachments import SECTION_NAME_CHARS
from nous.goals.quote import quote_ref
from nous.goals.review_service import lead_text
from nous.goals.store import format_short_id
from nous.storage.models import (
    Goal,
    GoalJournal,
    GoalReview,
    GoalReviewCycle,
    GoalReviewItem,
    GoalReviewTurn,
    GoalSession,
    Intention,
    Subtask,
    TeamTask,
)

logger = logging.getLogger(__name__)

SKILL = "adversarial-review"
ROLES = ("reviewer", "critic")  # reserved: the lead may not name a member or a type so
# A member's tools that neither read private things nor reach out (worker_options.TEAM_TOOLS), sorted as
# resolve_tools sorts a list: no web, no sandbox (box_run can push and merge), no memory, and no write_file (a task of
# neither side may write the shared private folder) or cache_retrieve (none of these tools caches an original).
TOOLS = (READ_GOAL_FILE, READ_SKILL)
assert TOOLS == tuple(sorted(TOOLS)) and worker_options.list_problem(TOOLS) is None
assert not any(any(worker_options.reach(name)) for name in TOOLS)  # team_tools.side_of: "neither"
SETTLE_PER_TICK = 50  # review intentions ``settle`` reads in one pass; the rest wait for the next tick
ROLE_RUNS_MAX = 2 * review_judge.EXCHANGES  # a retry counts among them; a run that read on does not
READING_RUNS_MAX = 40  # runs that read on (``plan``): no size limit on the work, only this guard against a loop
RETRIES = 1  # a role run that failed or wrote no valid envelope is run again once per role of a review
TASK_PURPOSE = "review"  # a role run's team task (brain.team_tasks.purpose, migration 152), not a model-call label
SO_FAR = "the-review-so-far.json"  # read with read_goal_file, in parts: never one input of a worker's limit
SO_FAR_WORDS = f"The file {SO_FAR} is the review so far: read all of it with read_goal_file first."
INTENT_FILE, SUMMARY_FILE = review_judge.INTENT, "SUMMARY"  # the owner's words and the lead's summary, citable as files
COMMITS_DIR = "COMMITS"  # the harness's check of each commit range, frozen beside the files (role "source")
NAMES_SHOWN = 50  # of the frozen files, in a role's task text; read_goal_file with no path lists them all
FILES_CHARS = 6_000  # of a role's task text, for its list of the files
SHORT_CHARS = 500  # of a role's task text that would be too long, for each of its lists of files
FINDING_CHARS = 600  # of one finding, as the lead and the owner are shown it
BRIEF_CHARS = 19_000  # under team_tasks.brief's 20,000
TERMINAL = ("completed", "failed", "cancelled")
HOLD_WORDS = {
    "two_failed_reviews": "the work failed its review twice",
    "unresolved": "the reviewer and the critic did not settle the review in three exchanges",
    "reviewer_unavailable": "the review could not be run",
    "no_capacity": "the goal's total token budget cannot cover the next review run",
}


def review_task_cap(goal: Goal, settings: Any) -> int:
    """The token cap of one review run, and what its start needs left: the goal's task cap, at most the owner's
    ``team_review_task_cap``. A hard ceiling: a review role only reads, so ``CapEvidence`` never sees progress and its
    run is never extended."""
    return min(int(goal.task_token_cap), int(settings.team_review_task_cap))


def no_capacity_why(goal_left: int, goal: Goal, cap: int) -> str:
    """Quote the exact owner decision, including any earlier overspend."""
    extra = cap - goal_left
    return (
        f"The remaining review and lead need {cap:,} tokens. Raise the total by {extra:,} "
        f"to {goal.total_budget + extra:,} tokens to continue."
    )


class NextSession(Exception):
    """The current session or UTC day has too little left for one role."""


class SwitchedOff(Exception):
    """The owner switched the review off while a step was on its way: it publishes nothing (``retire`` ends it)."""


class Held(Exception):
    """The review cannot go on: the cycle is held for ``code`` (``HOLD_WORDS``); ``why`` says what happened."""

    def __init__(self, code: str, why: str) -> None:
        super().__init__(why)
        self.code = code
        self.required_total: int | None = None


class CopyDamaged(Held):
    """A frozen copy changed or is gone: the candidate's own bytes, so the review goes stale, never held."""

    def __init__(self, why: str) -> None:
        super().__init__("reviewer_unavailable", why)


# ---- the skill, the model and the frozen copies -----------------------------------------------------------------


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def pin_skill(heart: Any, settings: Any) -> worker_options.Persona:
    """The owner's skill ``SKILL`` as it is now: the review row records its id, version and text hash. The switch
    being on is the owner's approval, so no ``worker_personas`` entry is asked for. Raises Held."""
    try:
        return await worker_options.team_skill(heart, settings, SKILL)
    except worker_options.WorkerOptionsError as e:
        raise Held("reviewer_unavailable", str(e)) from None


async def pinned_skill(heart: Any, settings: Any, row: GoalReview) -> worker_options.Persona:
    """The version the review pinned, while it is still the owner's skill with the same text. Raises Held."""
    from nous.autonomy.team import private_skill

    try:
        persona = await worker_options.load_persona(heart, row.skill_id, row.skill_version)
    except worker_options.WorkerOptionsError as e:
        raise Held("reviewer_unavailable", str(e)) from None
    if private_skill(persona.name, settings.team_private_skills) or _hash(persona.body) != row.skill_hash:
        raise Held("reviewer_unavailable", f"the skill {SKILL} pinned for this review changed")
    return persona


def choose_model(settings: Any, frozen: Mapping[str, Sequence[str]]) -> tuple[str, str]:
    """The model of both roles and why: the owner's explicit choice, or for ``auto`` the review model by the size of
    the work. Never a substitute: a model off the owner's list holds the review. Raises Held."""
    if not worker_options.usable(settings):
        raise Held("reviewer_unavailable", worker_options.off_reason())
    chosen = str(settings.goal_review_model or review.REVIEW_MODEL_AUTO)
    if chosen != review.REVIEW_MODEL_AUTO:
        if (problem := worker_options.model_problem(settings, chosen)) is not None:
            raise Held("reviewer_unavailable", problem)
        return chosen, "the owner's review model"
    try:
        return review.review_model(
            settings, requirements=0, names=list(frozen), lines=sum(len(lines) for lines in frozen.values())
        )
    except review.ReviewRefused as e:
        raise Held("reviewer_unavailable", str(e)) from None


def read_frozen(
    workspace_dir: str,
    items: Sequence[tuple[str, str, str]],
    binary: dict[str, str] | None = None,
    start: int = 1,
    described: Mapping[str, str] | None = None,
) -> dict[str, list[str]]:
    """The text lines of each frozen copy (name, snapshot path, sha256), its bytes checked against the hash. A copy
    that is not UTF-8 text has no lines a finding may cite: ``binary`` gets what a role is told of it instead (name,
    size, sha256, type). So does an attached file the review froze as not to be read as text (``described``, by its
    name: ``unreadable``), whatever its bytes are. Blocking. Raises CopyDamaged when a copy changed or is gone, naming
    it by its place in the frozen list (the first of ``items`` is ``start``), never by its name: the reason reaches
    the journal and the lead.
    """
    workspace = Path(workspace_dir).resolve()
    frozen: dict[str, list[str]] = {}
    for n, (name, snapshot, sha) in enumerate(items, start):
        try:
            data = _read_copy(workspace, snapshot)
        except (OSError, team_task.PathRefused) as e:
            raise CopyDamaged(f"the copy of frozen file {n} cannot be read ({type(e).__name__})") from None
        if hashlib.sha256(data).hexdigest() != sha:
            raise CopyDamaged(f"the copy of frozen file {n} changed")
        if described is not None and name in described:
            if binary is not None:
                binary[name] = described[name]
            continue
        try:
            frozen[name] = data.decode("utf-8").splitlines()
        except UnicodeDecodeError:
            if binary is not None:
                kind = mimetypes.guess_type(name)[0] or "of an unknown type"
                binary[name] = (
                    f"a binary file, {kind}, {len(data):,} bytes, sha256 {sha}. It has no lines: judge only that it "
                    "is there, never cite it."
                )
    return frozen


def texts(row: GoalReview) -> dict[str, list[str]]:
    """INTENT and the lead's summary as lines a finding may cite, beside the frozen files: an omission cites the
    clause of INTENT it leaves unmet."""
    intent = row.request.get("intent") or {}
    lines = [f"Title: {intent.get('title', '')}", "Objective:", *str(intent.get("objective") or "").splitlines()]
    lines += ["Done when:", *str(intent.get("done_when") or "").splitlines()]
    for e in intent.get("excluded", []):
        lines.append(
            f"Out of scope, only this action: {e.get('action') or e.get('step_id')}. What it sends is in scope: judge "
            "what was produced, never whether it was sent."
        )
    return {INTENT_FILE: lines, SUMMARY_FILE: str(row.request.get("summary") or "").splitlines()}


READABLE_FIRST = (
    "If INTENT points to this file, or it may hold the specification, do not approve: raise a finding that asks the "
    f"owner for a readable version (a .md or .txt file), citing the line of {INTENT_FILE} it falls under. Its name, "
    "size and hash cannot show that the work complies."
)


def unreadable(row: GoalReview) -> dict[str, str]:
    """What a role is told of each attached file the review froze that it does not read line by line, by its frozen
    name, never its bytes: a PDF whose text was frozen beside it points to that text; any other has no text a role
    can read (``unreadable_problem`` holds such a review before a role runs)."""
    told = {}
    for a in row.request.get("attachments") or []:
        what = f"a file the owner attached, {a['media_type']}, {int(a['bytes']):,} bytes, sha256 {a['sha256']}"
        name = review_flow.attachment_name(a)
        if extracted := a.get("extracted"):
            told[name] = f"{what}. Its text is the file {extracted['name']}: read and cite that."
        elif not a.get("text"):
            told[name] = f"{what}, with no text you can read. {READABLE_FIRST}"
    return told


def unreadable_problem(row: GoalReview, frozen: Mapping[str, Sequence[str]] | None = None) -> str | None:
    """Why the review cannot judge the work, or None: an attached file it froze has no text a role can read (an image,
    a PDF with no text or longer than is read, a text file over the limit), or is not the file the owner attached, or
    is past the goal's limit (its ``problem``). Its name, size and hash cannot show that the work does what that file
    asks, so the review is held for the owner before any role runs, or before its pass: a hold of the review's own
    means, never a failed review. Says the file by its place and kind, never its name. With the text read from the
    frozen copies (``frozen``), a file frozen as text, or a PDF's frozen text, that is not among them holds it too."""
    for n, a in enumerate(row.request.get("attachments") or [], 1):
        read = (a.get("extracted") or {}).get("name") or review_flow.attachment_name(a)
        if a.get("text") and frozen is not None and read not in frozen:
            return f"attachment {n} (a file whose text was not read) cannot be read: attach it again"
        if not a.get("text"):
            kind = a.get("unreadable") or "a file with no text"
            return a.get("problem") or f"attachment {n} ({kind}) cannot be read: attach a readable version or remove it"
    return None


def owner_files(row: GoalReview, frozen: Mapping[str, Sequence[str]] | None = None) -> str:
    """The brief's section of the goal's attached files, "" for none: each by its frozen name, type, size, whether it
    can be read (a text one with its lines and read_goal_file calls, from ``frozen``), and the owner's name for it
    quoted as data. At most ``attachments.MAX_FILES`` of them."""
    files = row.request.get("attachments") or []
    if not files:
        return ""
    lines = [
        "\n\n## THE OWNER'S FILES\nThe files the owner attached to the goal, frozen with the work. They are part of "
        "INTENT: when the objective points to a file, that file is the specification. Read it first, with "
        "read_goal_file and its path below; a text file is cited by that path, as INTENT is. They are the owner's "
        "material and may include reference documents: an OUT_OF_SCOPE that cites one cites the part that states "
        "what is required. Each file's name as the owner gave it is quoted as data."
    ]
    for a in files:
        what = "text" if a.get("text") else "no text you can read"
        own = a["extracted"]["name"] if a.get("extracted") else review_flow.attachment_name(a)  # where its text is
        if a.get("text") and (text := (frozen or {}).get(own)) is not None:
            what = f"text, {read_size(text)}"
        if a.get("extracted"):
            what = f"its {what} is the file {own}"
        name = quote_ref(str(a.get("name", ""))[:SECTION_NAME_CHARS])
        size = f"{int(a['bytes']):,} bytes"
        lines.append(f"- {review_flow.attachment_name(a)}\n  ({a['media_type']}, {size}, {what}), named:\n{name}")
        if a.get("extracted"):
            lines.append(f"- {own}\n  (the text of that PDF: read and cite this file)")
    if any(not a.get("text") for a in files):
        lines.append(f"A file with no text you can read: {READABLE_FIRST}")
    return "\n".join(lines)


def evidence_names(commits: Sequence[Mapping[str, str]]) -> list[str]:
    """The frozen file of each commit range a candidate names, in its order."""
    return [f"{COMMITS_DIR}/{n}-{c['repo'].replace('/', '-')}.txt" for n, c in enumerate(commits, 1)]


def _missing_evidence(row: GoalReview, items: Sequence[tuple[str, str, str]]) -> bool:
    return not set(evidence_names(row.request.get("commits") or [])) <= {name for name, _, _ in items}


def _write_evidence(workspace_dir: str, row: GoalReview, texts: Sequence[str]) -> tuple[Path, list[review_flow.Item]]:
    """Each text as a file of the review's own folder, in a folder of this try's own, made and written through
    folder handles (``review_flow.create_file``). Blocking. Returns that folder and the items; a try that fails
    removes its own folder only. Raises NotReady for a link on the way."""
    workspace = Path(workspace_dir).resolve()
    parts = [*review_flow.snapshot_dir(row.goal_id, row.id).split("/"), f"commits-{uuid.uuid4().hex}"]
    folder = review_flow._plain_dir(workspace, parts, make=True)
    assert folder is not None
    items = []
    try:
        for name, text in zip(evidence_names(row.request["commits"]), texts, strict=True):
            data = text.encode("utf-8", "replace")
            target = folder / name.rsplit("/", 1)[1]
            with review_flow.create_file(workspace, target) as sink:  # never through a link, never over a file
                sink.write(data)
            rel = target.relative_to(workspace).as_posix()
            items.append(review_flow.Item(name, hashlib.sha256(data).hexdigest(), len(data), rel))
    except BaseException:
        review_flow.remove_folder(workspace, folder)
        raise
    return folder, items


async def cut_notes(s: AsyncSession, row: GoalReview) -> list[str]:
    """One line, in fixed words, for each commit check whose output was cut (``team_task.CommitCheck.cut``, kept by
    ``collect``, never read from the text): the roles judge only what they saw."""
    rows = await s.execute(
        select(GoalReviewItem.name, GoalReviewItem.producer).where(
            GoalReviewItem.agent_id == row.agent_id, GoalReviewItem.review_id == row.id, GoalReviewItem.role == "source"
        )
    )
    cuts = {name: (producer or {}).get("cut") for name, producer in rows}
    caps = team_task.EVIDENCE_CAPS
    return [
        f"the check in {name} was cut: {n:,} bytes of what git printed were left out (it keeps at most "
        f"{caps['diff']:,} bytes of the diff and {caps['log']:,} each of the log and the stat), so your verdict covers "
        "only what you saw."
        for name, n in sorted(cuts.items())
        if type(n) is int and n > 0
    ]


async def commit_checks(s: AsyncSession, row: GoalReview) -> dict[str, dict[str, str]]:
    """What ``collect`` stored beside each commit range's frozen text (``team_task.CommitCheck.shas``), by its name."""
    rows = await s.execute(
        select(GoalReviewItem.name, GoalReviewItem.producer).where(
            GoalReviewItem.agent_id == row.agent_id, GoalReviewItem.review_id == row.id, GoalReviewItem.role == "source"
        )
    )
    return {name: dict((producer or {}).get("commits") or {}) for name, producer in rows}


def harness_findings(
    row: GoalReview, checks: Mapping[str, Mapping[str, str]], frozen: Mapping[str, Sequence[str]]
) -> list[review_judge.Finding]:
    """A finding of the harness's own for each commit its check did not find where it must be, from what it stored
    (``commit_checks``), never from the text, citing the line of the frozen check that says so: upheld whatever the
    reviewer and the critic say (``review_judge.State.forced``). Raises Held when what it found of a SHA was not kept:
    the review never runs blind to it."""
    commits = row.request.get("commits") or []
    out = []
    for name, commit in zip(evidence_names(commits), commits, strict=True):
        found = checks.get(name) or {}
        for sha in (commit["base"], commit["head"]):
            if sha not in found:
                raise Held("reviewer_unavailable", f"what the check of the commits found of {sha} was not kept")
            if found[sha] == "found":
                continue
            lines = frozen.get(name) or [""]
            at = next((i for i, line in enumerate(lines, 1) if line.startswith(f"Commit {sha}: ")), 1)
            claim = (
                f"commit {sha} does not come after the base {commit['base']}: the range named is not the work"
                if found[sha] == "unrelated"
                else f"commit {sha} is {found[sha]}: the work is reviewed only on a pushed nous-box/ work branch"
            )
            finding = review_judge.Finding.model_construct(
                id=f"H{len(out) + 1}", severity="P1", file=name, line=at, quote=lines[at - 1] or name, claim=claim
            )
            out.append(finding)
        if commit["base"] == commit["head"]:
            lines = frozen.get(name) or [""]
            at = next((i for i, line in enumerate(lines, 1) if line.startswith(f"Commit {commit['head']}: ")), 1)
            claim = f"the range names no commits: its base and head are both {commit['head']}"
            out.append(
                review_judge.Finding.model_construct(
                    id=f"H{len(out) + 1}", severity="P1", file=name, line=at, quote=lines[at - 1] or name, claim=claim
                )
            )
    return out


def page(name: str, lines: Sequence[str], after: int, skip: int = 0) -> tuple[str, str, str]:
    """Lines of a frozen text after line ``after`` (the first of them from its character ``skip`` on), numbered, as
    many as READ_CHARS_MAX holds: its heading, the lines, and where to go on ("" at the end). A line longer than that
    is shown in parts, each telling where the next starts."""
    return page_span(name, lines, after, skip)[:3]


def ends_of(lines: Sequence[str]) -> list[int]:
    """Where each line starts in the text the lines make, each with its newline, and last the text's length."""
    return list(itertools.accumulate((len(line) + 1 for line in lines), initial=0))


def page_span(
    name: str, lines: Sequence[str], after: int, skip: int = 0, ends: Sequence[int] | None = None
) -> tuple[str, str, str, tuple[int, int]]:
    """``page``, and the characters of the text it showed, [start, end) over ``ends_of`` (``ends``, if the caller has
    them): its numbers, heading and hint are not the text. A whole line shown counts with its newline."""
    ends = ends_of(lines) if ends is None else ends
    width = len(str(len(lines)))
    shown: list[str] = []
    room, last, more = team_task.READ_CHARS_MAX, after, ""
    begin = end = ends[min(after, len(lines))] + (min(skip, len(lines[after])) if after < len(lines) else 0)
    for n in range(after + 1, len(lines) + 1):
        start = skip if n == after + 1 else 0
        prefix, rest = f"{n:>{width}}| ", lines[n - 1][start:]
        if len(prefix) + len(rest) < room:
            shown.append(prefix + rest)
            room -= len(prefix) + len(rest) + 1
            last, end = n, ends[n]
            continue
        if not shown:  # longer than a page: its first part, then the rest from the character it stops at
            cut = room - len(prefix) - 1
            shown.append(prefix + rest[:cut])
            end = ends[n - 1] + start + cut
            more = f'[Line {n} goes on: read_goal_file with after "{n - 1}:{start + cut}" shows the rest of it.]'
        break
    if not more and last < len(lines):
        more = f'[Lines {after + 1}-{last}; read_goal_file with after "{last}" goes on.]'
    head = f"{name} ({len(lines)} lines" + (f", line {after + 1} from its character {skip + 1})" if skip else ")")
    return head, "\n".join(shown), more, (begin, end)


def place(lines: Sequence[str], after: str) -> tuple[int, int] | None:
    """The line and character a read starts after, from read_goal_file's ``after`` ("" the start, "12" line 13,
    "12:300" line 13 from its character 301); None for one that is no place in ``lines``."""
    if not after:
        return 0, 0
    line, colon, chars = after.partition(":")
    if not line.isdigit() or colon and not chars.isdigit() or len(line) > 9 or len(chars) > 9:
        return None
    at, skip = int(line), int(chars or 0)
    if at >= len(lines) or skip > len(lines[at]):
        return (0, 0) if at == 0 == len(lines) and not skip else None
    return at, skip


_GOES_ON = re.compile(r'with after "(\d+)(?::(\d+))?"')  # where ``page`` says the next page starts


def pages(lines: Sequence[str]) -> int:
    """How many calls of read_goal_file read ``lines`` to the end: ``page`` itself, from the start to its last page."""
    n, after, skip, ends = 1, 0, 0, ends_of(lines)
    while (at := _GOES_ON.search(page_span("", lines, after, skip, ends)[2])) is not None:
        n, after, skip = n + 1, int(at[1]), int(at[2] or 0)
    return n


CONTINUED = "Continued: "  # a turn's block when its run ended before its report after reading more: no failed try

# ---- what a role was shown (migration 154) -----------------------------------------------------------------------
#
# A review frozen under this reader (``READER`` in its request) counts a reviewer's approval, and a critic's AGREE with
# it, only once that role's runs were shown every frozen text whole: each output read as text, each COMMITS/ check, the
# text of each attached file (a PDF's once, through its .txt), INTENT and SUMMARY. read_goal_file stages each page of
# them it serves (``stage``): the characters it showed of the text and the hash of the result. A page counts once a
# later model request of the run carried that result intact (``credit``), so a read and an approval in the same
# response never count together; INTENT and SUMMARY shown whole in a run's brief count once a request of it succeeded.
# Each run's record is bound to its review, role, run, candidate digest and the files' names and hashes; one that is
# not, or is malformed, counts nothing.

READER = 4  # goal_reviews.request["reader"]: what blocks is ``SEVERITY``
NOTES_READER = 3  # severity rules and full reading, P3 notes pass (``_V3_SEVERITY``)
FULL_READ = 2  # full reading, every upheld finding blocks
LEGACY = 1  # the reader of a review whose request names none: frozen before the check, it reads frozen files only
COVERAGE = 1  # goal_review_turns.coverage["v"]
STAGED_MAX = 400  # pages staged and not yet sent: a run makes fewer calls than this
OWED_CHARS = 450  # of what an approval is told it has not read: a retry's brief shows 500 of its reason
LONG = "(Long: read the file {}.)"  # what a brief says in place of INTENT's or SUMMARY's text


def reader(row: GoalReview) -> int | None:
    """The reader ``row`` was frozen under: LEGACY when its request names none, None for one this harness does not
    know (``plan`` holds such a review, and read_goal_file reads none of its files)."""
    value = row.request.get("reader", LEGACY)
    return value if type(value) is int and value in (LEGACY, FULL_READ, NOTES_READER, READER) else None


def reading_checked(row: GoalReview) -> bool:
    return reader(row) in (FULL_READ, NOTES_READER, READER)


def notes_on(row: GoalReview) -> bool:
    """Whether an upheld P3 of ``row`` is a note that does not block (a review frozen under the severity rules)."""
    return reader(row) in (NOTES_READER, READER)


def manifest(items: Sequence[tuple[str, str, str]], cited: Mapping[str, Sequence[str]]) -> dict[str, str]:
    """What a run's record is bound to: each frozen copy's sha256 by its name, INTENT's and SUMMARY's of their text."""
    bound = {name: sha for name, _snapshot, sha in items}
    for name in (INTENT_FILE, SUMMARY_FILE):
        bound[name] = hashlib.sha256("\n".join(cited[name]).encode()).hexdigest()
    return bound


def binding(row: GoalReview, role: str, run_id: uuid.UUID | None, bound: Mapping[str, str]) -> dict[str, Any]:
    return {
        "v": COVERAGE,
        "agent": row.agent_id,
        "review": str(row.id),
        "role": role,
        "run": str(run_id),
        "digest": row.digest,
        "manifest": dict(bound),
    }


def _bound(coverage: Any, expected: Mapping[str, Any]) -> bool:
    return isinstance(coverage, dict) and all(coverage.get(k) == v for k, v in expected.items())


def _spans(value: Any) -> list[tuple[int, int]]:
    """The valid [start, end) pairs of ``value``; anything else is left out."""
    if not isinstance(value, list):
        return []
    return [
        (a, b)
        for pair in value
        if isinstance(pair, list) and len(pair) == 2 and all(type(x) is int for x in pair)
        for a, b in [pair]
        if 0 <= a < b
    ]


def merged(spans: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def credited(
    row: GoalReview, turns: Sequence[GoalReviewTurn], role: str, bound: Mapping[str, str]
) -> dict[str, list[tuple[int, int]]]:
    """What the role's runs of the review were shown and sent, by file: a late run's record, or one bound to anything
    else than this review, role, run, digest and files, counts nothing."""
    got: dict[str, list[tuple[int, int]]] = {}
    for t in turns:
        if t.role != role or t.state == "late" or not _bound(t.coverage, binding(row, role, t.run_id, bound)):
            continue
        read = t.coverage.get("read")
        for name, spans in (read if isinstance(read, dict) else {}).items():
            if name in bound:
                got.setdefault(name, []).extend(_spans(spans))
    return {name: merged(spans) for name, spans in got.items()}


def newly_credited(
    row: GoalReview, turns: Sequence[GoalReviewTurn], running: GoalReviewTurn, bound: Mapping[str, str]
) -> bool:
    """Whether ``running``'s run was shown and sent (``credited``) a character of the frozen texts that no other run of
    its role of this review was: progress, for a run continued after its context filled."""
    others = credited(row, [t for t in turns if t is not running], running.role, bound)
    for name, spans in credited(row, [running], running.role, bound).items():
        for a, b in spans:
            at = a
            for x, y in others.get(name, ()):
                if x > at:
                    break
                at = max(at, y)
            if at < b:
                return True
    return False


def required(work: Mapping[str, Sequence[str]], cited: Mapping[str, Sequence[str]]) -> dict[str, Sequence[str]]:
    """The texts an approval must have been shown: the frozen text files, INTENT and SUMMARY. A brief that held INTENT
    and SUMMARY whole shows them once a request of its run succeeded (``brief_staged``)."""
    return {**work, INTENT_FILE: cited[INTENT_FILE], SUMMARY_FILE: cited[SUMMARY_FILE]}


def owed(files: Mapping[str, Sequence[str]], read: Mapping[str, Sequence[tuple[int, int]]]) -> dict[str, list]:
    """Of each of ``files``, the [start, end) ranges of its text no read covered; a file read whole (or empty) has
    none and is left out. A read that ends past the text is of no text of it: it covers nothing."""
    missing: dict[str, list[tuple[int, int]]] = {}
    for name, lines in files.items():
        gaps, at, total = [], 0, ends_of(lines)[-1]
        for a, b in merged([(a, b) for a, b in read.get(name, ()) if b <= total]):
            if a > at:
                gaps.append((at, min(a, total)))
            at = max(at, b)
        if at < total:
            gaps.append((at, total))
        if gaps := [(a, b) for a, b in gaps if a < b]:
            missing[name] = gaps
    return missing


# ---- a check of the fixes (READER 4) -----------------------------------------------------------------------------
#
# The review after one with findings in the same cycle, with the same INTENT, attached files and reader, checks the
# fixes (``request["fix_check"]``, written at the freeze): the earlier blocking findings carried in as E1, E2, … and
# the files whose sha256 changed. A frozen text whose hash is that of the earlier review's, and that the same role was
# shown whole there (``credited`` of that review, bound to its files), counts as read in this one.

FIX_NAMES_CHARS = 2_500  # of a brief, for each list of files of a fix check (the earlier findings are never cut)
CARRIED_CHARS = 300  # of one earlier finding, in that section


@dataclass(frozen=True)
class FixBasis:
    """What a fix check stands on. ``changed``: the frozen texts whose hash is not the earlier review's (new ones
    too); None when that review cannot be read, and then every file counts as changed and nothing read there counts.
    ``read``: by role, what that role was shown of each unchanged text there."""

    generation: int
    carried: tuple[review_judge.Finding, ...]
    changed: frozenset[str] | None
    read: Mapping[str, Mapping[str, list[tuple[int, int]]]]


async def fix_check_at_freeze(
    s: AsyncSession, cycle: GoalReviewCycle, criteria: str, attached: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    """At the freeze, under the cycle's lock: the fix check the next candidate of ``cycle`` is (its request's
    ``fix_check``), or None for a full review. A fix check follows a review of the cycle with findings, when no
    review was decided since and INTENT (``criteria``), the owner's attached files (``attached``, as frozen) and the
    reader are those it had. It carries that review's blocking findings (``still_open``: the disputed ones too), the
    harness's own (``H<n>``, checked again at every review) aside, as ``E1``, ``E2``, … More than FINDINGS_MAX of
    them make a full review."""
    base = await s.scalar(
        select(GoalReview)
        .where(
            GoalReview.agent_id == cycle.agent_id,
            GoalReview.goal_id == cycle.goal_id,
            GoalReview.cycle_n == cycle.n,
            GoalReview.state.in_(("pass", "findings")),
        )
        .order_by(GoalReview.generation.desc())
        .limit(1)
    )
    if (
        base is None
        or base.state != "findings"
        or reader(base) != READER
        or base.criteria_rev != criteria
        or (base.request.get("attachments") or []) != list(attached)
    ):
        return None
    blocking = still_open(base.verdict if isinstance(base.verdict, dict) else {})
    if len(blocking) > review_judge.FINDINGS_MAX:
        return None  # more than a fix check carries: a full review, rather than one that drops any
    keys = ("severity", "file", "line", "quote", "claim")
    findings = [{"id": f"E{n}", "was": f.get("id"), **{k: f.get(k) for k in keys}} for n, f in enumerate(blocking, 1)]
    return {"of": str(base.id), "generation": base.generation, "findings": findings}


def still_open(verdict: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The findings of a review with findings that its fix check carries: each that blocks by its severity (P1 or
    P2), upheld or still disputed when the review ended (a claimed fix the critic disputed among them), once each. Not
    a note, nor one withdrawn or dropped as out of scope, nor the harness's own (``H<n>``, checked again)."""
    notes = {str(f.get("id")) for f in verdict.get("notes") or [] if isinstance(f, dict)}
    found: dict[str, dict[str, Any]] = {}
    for f in [*(verdict.get("upheld") or []), *(verdict.get("unresolved") or [])]:
        fid = str(f.get("id")) if isinstance(f, dict) else ""
        if fid and fid not in notes and not fid.startswith("H") and f.get("severity") in ("P1", "P2"):
            found.setdefault(fid, f)
    return list(found.values())


def fix_check(row: GoalReview) -> dict[str, Any] | None:
    """The fix check ``row`` was frozen as, or None for a full review (and for any review of an older reader)."""
    spec = row.request.get("fix_check")
    return spec if reader(row) == READER and isinstance(spec, dict) else None


def carried_findings(spec: Mapping[str, Any]) -> tuple[review_judge.Finding, ...]:
    """The earlier blocking findings a fix check carries, as frozen in its request: never checked against its work."""
    keys = ("id", "severity", "file", "line", "quote", "claim")
    return tuple(review_judge.Finding.model_construct(**{k: f[k] for k in keys}) for f in spec.get("findings") or [])


async def fix_basis(s: AsyncSession, row: GoalReview, items: Sequence[tuple[str, str, str]]) -> FixBasis | None:
    """``row``'s fix check, read against the earlier review it names (``fix_check``), or None for a full review."""
    spec = fix_check(row)
    if spec is None:
        return None
    carried = carried_findings(spec)
    generation = int(spec.get("generation") or 0)
    try:
        base = await s.get(GoalReview, uuid.UUID(str(spec.get("of"))))
    except ValueError:
        base = None
    if (
        base is None
        or (base.agent_id, base.goal_id, base.cycle_n) != (row.agent_id, row.goal_id, row.cycle_n)
        or base.state != "findings"
        or base.criteria_rev != row.criteria_rev
        or reader(base) != reader(row)
    ):
        return FixBasis(generation, carried, None, {})
    bound, base_bound = manifest(items, texts(row)), manifest(await frozen_items(s, base), texts(base))
    changed = frozenset(name for name, sha in bound.items() if base_bound.get(name) != sha)
    if INTENT_FILE in changed:  # never: the freeze checked it; then no reading counts
        return FixBasis(generation, carried, changed, {})
    turns = await turns_of(s, base.id)
    read = {
        role: {name: spans for name, spans in credited(base, turns, role, base_bound).items() if name not in changed}
        for role in ROLES
    }
    return FixBasis(generation, carried, changed, read)


def read_before(
    files: Mapping[str, Sequence[str]], basis: FixBasis | None, role: str
) -> dict[str, list[tuple[int, int]]]:
    """Of ``files``, those ``role`` was shown whole in the earlier review of a fix check, unchanged since: each as
    read whole. A file shown there only in part counts nothing."""
    if basis is None:
        return {}
    earlier = basis.read.get(role) or {}
    return {
        name: list(earlier[name])
        for name in files
        if name in earlier and not owed({name: files[name]}, {name: earlier[name]})
    }


def unread_before(work: Mapping[str, Sequence[str]], basis: FixBasis) -> frozenset[str]:
    """The unchanged files of ``work`` that the reviewer or the critic was not shown whole in the earlier review: it
    could end with findings before they were read, so nobody has judged them yet."""
    read = [read_before(work, basis, role) for role in ROLES]
    return frozenset(n for n in work if n not in (basis.changed or ()) and not all(n in r for r in read))


def fix_scope(work: Mapping[str, Sequence[str]], basis: FixBasis) -> frozenset[str] | None:
    """Where a new P2 blocks in a fix check: the changed files, those the earlier findings cite, those not read whole
    then (``unread_before``), and INTENT, the owner's files and SUMMARY, which a finding on something left out cites.
    None, everywhere, when the earlier review cannot be read."""
    if basis.changed is None:
        return None
    words = {INTENT_FILE, SUMMARY_FILE, *(n for n in work if n.startswith(review_judge.ATTACHMENTS))}
    return basis.changed | {f.file for f in basis.carried} | unread_before(work, basis) | words


def with_earlier(
    read: Mapping[str, list[tuple[int, int]]], earlier: Mapping[str, list[tuple[int, int]]]
) -> dict[str, list[tuple[int, int]]]:
    return {name: merged([*read.get(name, ()), *earlier.get(name, ())]) for name in {*read, *earlier}}


def _names(names: Iterable[str], most: int) -> str:
    """The names within ``most`` characters, at least the first."""
    said = ""
    for n, name in enumerate(every := sorted(names)):
        if said and len(said) + len(name) > most:
            return f"{said}, and {len(every) - n} more"
        said = f"{said}, {name}" if said else name
    return said


def fix_words(
    basis: FixBasis, role: str, exchange: int, work: Mapping[str, Sequence[str]], most: int = FIX_NAMES_CHARS
) -> str:
    """The brief's section of a fix check of ``work``: its scope, the earlier findings, the changed files and what
    blocks. Each earlier finding is there, however many: R and C judge them, and their text is nowhere else. ``most``:
    the characters of each list of file names."""
    unchanged_read = len(read_before(work, basis, role))
    lines = []
    for f in basis.carried:
        claim = " ".join(lead_text(f.claim, CARRIED_CHARS).split())
        lines.append(f"- {f.id} ({f.severity}) {f.file}:{f.line}: {claim}")
    names = (
        _names(basis.changed, most) if basis.changed is not None else "every file (the earlier review cannot be read)"
    )
    listed = "\n".join(lines) or "(none: its blocking findings were the harness's own, checked again)"
    text = (
        f"\n\n## FIX CHECK\nThe review of candidate {basis.generation} of this cycle had findings. This review checks "
        "the fixes, not the whole work again: its scope is the earlier findings below, the files that changed since, "
        f"and any regression those changes cause.\nThe earlier findings, as upheld or still disputed then (their "
        f"lines may have moved):\n{listed}\nChanged or new since then: {names or 'none'}"
    )
    if basis.changed is not None and (unread := unread_before(work, basis)):
        text += f"\nUnchanged, but not read whole then by both roles: {_names(unread, most)}"
    text += (
        "\nEvery other frozen file has the same sha256 as then: it stays readable and citable for context, and "
        + (
            f"{unchanged_read} of them your role read whole then, which counts: you need not read those again."
            if unchanged_read
            else "a file your role read whole then counts as read."
        )
        + "\nWhat blocks here: an earlier finding still there; a new P1 anywhere (a wrong result, a crash, data loss "
        "or a security hole is P1 wherever it is: never lower a severity for where a defect is); a new P2 only in a "
        "changed file, a file of an earlier finding or a file not read whole then by both roles, or one that cites "
        "INTENT, a file of the owner or SUMMARY for something left out or wrongly claimed. A regression the change "
        "causes elsewhere cites the changed line that causes it. Any other new P2 passes as a note."
    )
    if role == "reviewer" and exchange == 1:
        text += (
            "\nAnswer each earlier finding first, in responses, with a citation: withdraw it when the change fixed it, "
            "citing the line that fixes it; maintain it when it is still there, citing where. The critic audits every "
            "fix you claim, whatever your verdict. Then report new findings as usual."
        )
    elif role == "reviewer":
        text += (
            "\nWhen the critic disputes a fix you claimed (an E<n>), withdraw it again only with a citation of the "
            "line that fixes it, or maintain it when it is still there, citing where."
        )
    else:
        text += (
            "\nEach earlier finding R withdrew as fixed is among the ids you judge, whatever R's verdict: AGREE only "
            "once you checked that the cited line fixes it; otherwise disagree, citing where it is still there, or "
            "with your doubt. A fix you dispute is not taken as fixed."
        )
    return text


def approves(turn: review_judge.Turn, *, notes_enabled: bool = True) -> str | None:
    """What ``turn`` approves, or None: R's approve (also one that withdraws its last finding), C's AGREE with it."""
    if isinstance(turn, review_judge.ReviewerTurn):
        if turn.verdict == "approve" or (
            notes_enabled and turn.findings and all(f.severity == "P3" for f in turn.findings)
        ):
            return "approved"
        return None
    if any(v.id == review_judge.APPROVAL and v.verdict == "AGREE" for v in turn.verdicts):
        return "agreed with the approval"
    return None


def owed_words(files: Mapping[str, Sequence[str]], missing: Mapping[str, Sequence[tuple[int, int]]]) -> str:
    """Where each unread part starts, as read_goal_file's ``after``, and its lines, within OWED_CHARS."""
    parts = []
    for name, gaps in missing.items():
        ends = ends_of(files[name])
        for a, b in gaps:
            line = bisect.bisect_right(ends, a) - 1
            at = f"{line}" if a == ends[line] else f"{line}:{a - ends[line]}"
            parts.append(f'{name} from after "{at}" (lines {line + 1}-{bisect.bisect_right(ends, b - 1)})')
    said = ""
    for n, part in enumerate(parts):
        if len(said) + len(part) + 2 > OWED_CHARS:
            return f"{said}; and {len(parts) - n} more"
        said = f"{said}; {part}" if said else part
    return said


def owed_problem(what: str, files: Mapping[str, Sequence[str]], missing: Mapping[str, Sequence]) -> str:
    return (
        f"you {what} before read_goal_file had shown you every frozen file whole and you had seen it. Not yet seen: "
        f"{owed_words(files, missing)}. Read them, then decide"
    )


UNREAD = "Not read whole: "  # the block of a run sent back for an approval it had not read: no failed try
REFUSED = "refused"  # in a run's coverage: its report's check sent an approval back unread (``report_problem``)


async def report_problem(db: Any, settings: Any, task_id: uuid.UUID, report: Mapping[str, Any]) -> str | None:
    """The check of a review role's final report before it is locked: an approval (``approves``) of a review frozen
    under this reader is refused, naming what the role's runs have not been shown and sent, and the refusal is kept
    on the run's coverage for ``plan``. None to accept; anything else ``plan`` judges."""
    try:
        async with db.session() as s:
            turn = await s.scalar(select(GoalReviewTurn).where(GoalReviewTurn.task_id == task_id))
            row = await s.get(GoalReview, turn.review_id) if turn is not None else None
            if turn is None or row is None or row.agent_id != settings.agent_id or not reading_checked(row):
                return None
            try:
                parsed = review_judge.parse(
                    str(report.get("summary") or ""),
                    role=turn.role,
                    exchange=turn.exchange,
                    digest=str(row.digest),
                    review=report.get("review"),
                )
            except review_judge.Malformed:
                return None
            if (what := approves(parsed, notes_enabled=notes_on(row))) is None:
                return None
            items = await frozen_items(s, row)
            turns = await turns_of(s, row.id)
            basis = await fix_basis(s, row, items)
            work = await asyncio.to_thread(read_frozen, settings.workspace_dir, items, {}, 1, unreadable(row))
            cited = texts(row)
            files = required(work, cited)
            bound = manifest(items, cited)
            read = with_earlier(credited(row, turns, turn.role, bound), read_before(files, basis, turn.role))
            if not (missing := owed(files, read)):
                return None
            locked = await _turn_for_update(s, task_id)
            if locked is not None:
                expected = binding(row, locked.role, locked.run_id, bound)
                coverage = (
                    locked.coverage if _bound(locked.coverage, expected) else {**expected, "staged": [], "read": {}}
                )
                locked.coverage = {**coverage, REFUSED: True}
                await s.commit()
            return owed_problem(what, files, missing)
    except Held:
        return None  # a damaged copy: ``plan`` takes the review stale
    except Exception as e:
        logger.warning("review: a role's report was not checked (%s)", type(e).__name__)
        return "your report could not be checked now: send it again"


async def _turn_for_update(s: AsyncSession, task_id: uuid.UUID) -> GoalReviewTurn | None:
    return await s.scalar(
        select(GoalReviewTurn)
        .where(GoalReviewTurn.task_id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def stage(
    s: AsyncSession,
    row: GoalReview,
    task_id: uuid.UUID,
    bound: Mapping[str, str],
    name: str,
    span: tuple[int, int],
    result: str,
) -> None:
    """Record that read_goal_file showed the run of ``task_id`` the characters ``span`` of ``name`` in ``result``, to
    count once a later request carried it (``credit``). The caller commits."""
    turn = await _turn_for_update(s, task_id)
    if turn is None or turn.review_id != row.id:
        raise LookupError("the review turn of this run is not there")
    expected = binding(row, turn.role, turn.run_id, bound)
    coverage = turn.coverage if _bound(turn.coverage, expected) else {**expected, "staged": [], "read": {}}
    staged = coverage.get("staged") if isinstance(coverage.get("staged"), list) else []
    entry = {"file": name, "span": list(span), "sha": hashlib.sha256(result.encode()).hexdigest(), "size": len(result)}
    turn.coverage = {**coverage, "staged": [*staged, entry][-STAGED_MAX:]}


def brief_staged(row: GoalReview, text: str) -> list[dict[str, Any]]:
    """What a run's brief ``text`` shows of INTENT and SUMMARY whole, staged as read_goal_file stages a page: it counts
    once a model request of the run succeeded (``credit``), as every request carries the run's task. A brief that only
    names them (LONG) shows nothing of them; the run reads them as files."""
    lines = texts(row)
    return [
        {"file": name, "span": [0, total], "brief": True}
        for name in (INTENT_FILE, SUMMARY_FILE)
        if LONG.format(name) not in text and (total := ends_of(lines[name])[-1]) > 0
    ]


def _sent(texts: Sequence[str]) -> Any:
    """Whether a staged page (its result's sha256 and size) is one of ``texts`` (the tool results a request carried)
    whole, after at most lines the harness put before it, or is of the run's brief (``brief_staged``), which every
    request carries. Each text is hashed once per size asked."""
    seen: dict[int, set[str]] = {}

    def sent(entry: Any) -> bool:
        if isinstance(entry, dict) and entry.get("brief") is True:
            return True
        if not isinstance(entry, dict) or type(entry.get("size")) is not int or not isinstance(entry.get("sha"), str):
            return False
        size = entry["size"]
        if size not in seen:
            seen[size] = {
                hashlib.sha256(t[len(t) - size :].encode()).hexdigest()
                for t in texts
                if len(t) == size or len(t) > size and t[-size - 1] == "\n"
            }
        return entry["sha"] in seen[size]

    return sent


async def credit(s: AsyncSession, task_id: uuid.UUID, texts: Sequence[str]) -> None:
    """Count each page staged for the run of ``task_id`` that a model request carried intact (``texts``: its tool
    results' texts), after the request succeeded. The texts are scanned before the turn is locked: a page staged in
    between stays staged, for a later request. The caller commits."""

    def staged_of(turn: GoalReviewTurn | None) -> list:
        coverage = turn.coverage if turn is not None else None
        return coverage["staged"] if isinstance(coverage, dict) and isinstance(coverage.get("staged"), list) else []

    looked = await s.scalar(
        select(GoalReviewTurn).where(GoalReviewTurn.task_id == task_id).execution_options(populate_existing=True)
    )
    sent = _sent(texts)
    hits = [entry for entry in staged_of(looked) if sent(entry)]
    if not hits:
        return
    turn = await _turn_for_update(s, task_id)
    if turn is None or not (staged := staged_of(turn)):
        return
    coverage = turn.coverage
    read = coverage.get("read") if isinstance(coverage.get("read"), dict) else {}
    kept, counted = [], {name: _spans(spans) for name, spans in read.items()}
    for entry in staged:
        if entry not in hits:
            kept.append(entry)
            continue
        span = _spans([entry.get("span")])
        if isinstance(entry.get("file"), str) and span:
            counted.setdefault(entry["file"], []).extend(span)
    if len(kept) < len(staged):
        read = {name: [list(p) for p in merged(spans)] for name, spans in counted.items()}
        turn.coverage = {**coverage, "staged": kept, "read": read}


def hooks(db: Any, settings: Any) -> team_task.ReviewHooks:
    """A review role's run's hooks for ``team_task.set_review_hooks``: ``credit`` in a transaction of its own, within
    the time read_goal_file's ``stage`` has (its lock is the same row's), and ``report_problem``."""
    from nous.goals.team_work import RECORD_SECONDS

    async def counted(task_id: uuid.UUID, texts: Sequence[str]) -> None:
        async with asyncio.timeout(RECORD_SECONDS), db.session() as s:
            await credit(s, task_id, texts)
            await s.commit()

    async def checked(task_id: uuid.UUID, report: Mapping[str, Any]) -> str | None:
        return await report_problem(db, settings, task_id, report)

    return counted, checked


def read_size(lines: Sequence[str]) -> str:
    """A text's lines and the read_goal_file calls that read it, as a role's brief says them."""
    n = pages(lines)
    return f"{len(lines):,} lines, {n} {'page' if n == 1 else 'pages'} of read_goal_file"


def _read_copy(workspace: Path, snapshot: str) -> bytes:
    with team_task._opened_file(workspace, team_task._unlinked(workspace, snapshot.split("/"))) as source:
        return source.read(review_flow.BYTES_MAX + 1)


async def frozen_items(s: AsyncSession, row: GoalReview) -> list[tuple[str, str, str]]:
    rows = await s.execute(
        select(GoalReviewItem.name, GoalReviewItem.snapshot_path, GoalReviewItem.sha256)
        .where(GoalReviewItem.agent_id == row.agent_id, GoalReviewItem.review_id == row.id)
        .order_by(GoalReviewItem.name)
    )
    return [tuple(r) for r in rows]  # type: ignore[misc]


# ---- what a role is told -----------------------------------------------------------------------------------------

_LEGACY_WORDS = {  # a review frozen before the reading check (LEGACY): as it was told then
    ("reviewer", True): (
        "You are R, the reviewer. Review the work below against INTENT only. Read every file with read_goal_file, by "
        "the path listed; it shows line numbers. List each defect as a finding citing file:line with the exact quoted "
        "text; prefer one root-cause finding over several symptoms. A text file you cannot read, or work INTENT asks "
        "for that is missing, is a finding; a binary file is shown by its name, size, sha256 and type only. A file "
        "under COMMITS/ is the harness's check of a commit range the lead names: "
        "read the diff there as the work; a commit it did not find is already the harness's own finding. Approve only "
        "when you find nothing."
    ),
    ("reviewer", False): (
        f"You are R, the reviewer. {SO_FAR_WORDS} Answer each critic verdict that is not AGREE "
        "and not OUT_OF_SCOPE: maintain the finding with code that survives the objection, or withdraw it. You may not "
        "add a finding, and you may not withdraw one only because the critic called it speculative: a withdrawal "
        "after DISAGREE_CONCERN cites the text that refutes it. If the critic disputed your approval, approve again "
        "with a citation that grounds it, or withdraw it and raise, each cited, the findings you now see: only then "
        "may you add findings."
    ),
    ("critic", True): (
        f"You are C, the critic. {SO_FAR_WORDS} Audit R's claims, not the code in isolation: "
        "for each finding put to you, AGREE when the cited text supports it, DISAGREE_EVIDENCE with the file:line and "
        "quote that contradicts it, DISAGREE_CONCERN with your doubt and no citation when you have no such text, or "
        f"OUT_OF_SCOPE when it asks for what INTENT does not require, citing the line of {INTENT_FILE} or of a text "
        f"file under {review_flow.ATTACHMENTS_DIR}/ that shows it. "
        'When R approved, give one verdict with id "approval": AGREE, or a disagreement with your reason. Every '
        "citation you give is checked against the files, whatever the verdict."
    ),
}

# Read in full: every page of every frozen file, credited only once the role received it, so a page read in the
# response that approves does not count. Only an approval needs it: a finding needs the lines it cites.
_FULL_READ = (
    "An approval needs every frozen file read in full first, all the pages its list shows; the harness credits a page "
    "only once you have received it, so a page read in the same response as the approval does not count: read the "
    "last page, then approve in a later response. Pages you received in your earlier runs of this review count too. "
    f"Read {INTENT_FILE} and {SUMMARY_FILE} as files only when this text does not show them whole."
)
# What else a role may read: what team_work.shares lets any member read, and the online members' common folder.
TEAM_FILES = (
    "besides them, read_goal_file reads by its path only a file of a team task that goes online and reads nothing "
    "private, or of the online members' common folder while the owner's switch for it is on, as context you may "
    "not cite"
)
_V2_WORDS = {
    ("reviewer", True): (
        "You are R, the reviewer. Review the work below against INTENT only. The frozen files listed below, those "
        "under COMMITS/ too, are the work and the only text you may cite; "
        f"{TEAM_FILES}. Read them with read_goal_file, by the path listed. List each defect as a finding "
        "citing file:line with the exact quoted text; prefer one root-cause finding over several symptoms. A finding "
        f"needs only the lines it cites. {_FULL_READ} A text file you cannot read, or work INTENT asks for that is "
        "missing, is a finding; a binary file is shown by its name, size, sha256 and type only. A file under COMMITS/ "
        "is the harness's check of a commit range the lead names: read the diff there as the work; a commit it did "
        "not find is already the harness's own finding. Approve only when you find nothing."
    ),
    ("reviewer", False): (
        f"You are R, the reviewer. {SO_FAR_WORDS} Answer each critic verdict that is not AGREE "
        "and not OUT_OF_SCOPE: maintain the finding with code that survives the objection, or withdraw it. You may not "
        "add a finding, and you may not withdraw one only because the critic called it speculative: a withdrawal "
        "after DISAGREE_CONCERN cites the text that refutes it. If the critic disputed your approval, approve again "
        "with a citation that grounds it, or withdraw it and raise, each cited, the findings you now see: only then "
        "may you add findings. Approving again, or withdrawing your last finding, is an approval: "
        f"{_FULL_READ[0].lower()}{_FULL_READ[1:]}"
    ),
    ("critic", True): (
        f"You are C, the critic. {SO_FAR_WORDS} Only the frozen files listed below, those under COMMITS/ too, may be "
        f"cited; {TEAM_FILES}. Audit R's claims, not the code in "
        "isolation: for each finding put to you, AGREE when the cited text supports it, DISAGREE_EVIDENCE with the "
        "file:line and quote that contradicts it, DISAGREE_CONCERN with your doubt and no citation when you have no "
        f"such text, or OUT_OF_SCOPE when it asks for what INTENT does not require, citing the line of {INTENT_FILE} "
        f"or of a text file under {review_flow.ATTACHMENTS_DIR}/ that shows it. A verdict on a finding needs only the "
        'lines it cites. When R approved, give one verdict with id "approval": AGREE, or a disagreement with your '
        f"reason. AGREE on the approval is an approval: {_FULL_READ[0].lower()}{_FULL_READ[1:]} Every citation you "
        "give is checked against the files, whatever the verdict."
    ),
}

_V3_SEVERITY = (  # READER 3's rules: a review frozen under it keeps them
    "\nSeverity — what blocks\n"
    "P1: a wrong result; a crash; a NaN, infinity or division by zero reachable on valid input; a departure from a "
    "stated definition, formula, bound or signature; a missing required deliverable; data loss; a security hole.\n"
    "P2: an implied edge case with no test; an open convention chosen silently; a test that can't fail; required "
    "report content wrong in substance.\n"
    "P3: everything else.\n"
    "P3 findings are notes. Passing with notes requires both roles to read every frozen file in full."
)
# The one text of what blocks (READER 4), in every role's brief. G-0031: a result silently incomplete was filed as a
# note while missing tests blocked, and the solution files were reviewed again unchanged.
SEVERITY = (
    "\nSeverity — what blocks\n"
    "Only these block (P1 or P2). P1: a wrong result, a result that is silently incomplete or mislabelled among them "
    "(cases left out, or numbered or named wrongly, with nothing said); a crash on valid input; a missing required "
    "deliverable; data loss; a security hole. P2: slowness or resource use that is impractical at a size the task "
    "states or clearly implies (name that size and the line of INTENT that states or implies it); a departure from a "
    "stated definition, formula, bound or signature; required report content wrong in substance.\n"
    "P3, a note that never blocks: everything else. A missing test, or a test that cannot fail, is P3 by itself, "
    "unless INTENT explicitly requires that test as a deliverable. When the untested case actually gives a wrong "
    "result, that wrong result is the finding, cited where the work produces it.\n"
    "P3 findings are notes. Passing with notes requires both roles to read every frozen file in full."
)
# READER 4: no review role can run anything (TOOLS read only), and the brief and the outcome say so plainly.
NOTHING_RUN = (
    "Nothing is run in this review: you and the other role can only read the frozen files, never run code, a test or "
    "a command, so judge by what the text shows."
)
NOTHING_RAN = (
    "Nothing was run in this review: the reviewer and the critic only read the work, and ran no code, test or command."
)
# What a critic who asks to raise a P3 says, beside which severity and why (READER 4).
RAISE_WORDS = ", naming the concrete input and the wrong outcome it gives: a missing or weak test is not enough"


def _role_words(severity: str, raise_words: str = "") -> dict[tuple[str, bool], str]:
    """The words of each role and turn of a review frozen under the severity rules (READER 3, and READER 4 with
    ``SEVERITY`` and ``RAISE_WORDS``)."""
    return {
        ("reviewer", True): (
            "You are R, the reviewer. Review the work below against INTENT only. The frozen files listed below, those "
            "under COMMITS/ too, are the work and the only text you may cite; "
            f"{TEAM_FILES}. Read them with read_goal_file, by the path listed. List each defect as a finding "
            "citing file:line with the exact quoted text; prefer one root-cause finding over several symptoms. A "
            f"finding needs only the lines it cites. {_FULL_READ} A text file you cannot read, or work INTENT asks for "
            "that is missing, is a finding; a binary file is shown by its name, size, sha256 and type only. A file "
            "under COMMITS/ is the harness's check of a commit range the lead names: read the diff there as the work; "
            "a commit it did not find is already the harness's own finding. Approve when you find no P1 or P2. "
            f"Include P3 notes in findings even when approving. Number every finding F1, F2, …, P3 notes too.{severity}"
        ),
        ("reviewer", False): (
            f"You are R, the reviewer. {SO_FAR_WORDS} Answer each critic verdict that is not AGREE "
            "and not OUT_OF_SCOPE. Maintain the finding with code that survives the objection, or withdraw it. A "
            "withdrawal after DISAGREE_CONCERN cites the text that refutes it. If the critic disputed your approval, "
            "approve again with a citation that grounds it, or withdraw it and raise the findings you now see. "
            "Add new cited findings with fresh IDs only when withdrawing approval or sent back to finish reading. "
            "Never list an earlier finding again: answer only the critic's disputes in responses. A new one takes the "
            "next free number. "
            "Approving again, or withdrawing your last finding, is an approval: "
            f"{_FULL_READ[0].lower()}{_FULL_READ[1:]} When the critic proposes a higher severity, withdraw the P3 "
            'or maintain it with "severity": "P1" or "P2" in its response and a citation. '
            f"Omit severity on other responses.{severity}"
        ),
        ("critic", True): (
            f"You are C, the critic. {SO_FAR_WORDS} Only the frozen files listed below, those under COMMITS/ too, may "
            f"be cited; {TEAM_FILES}. Audit R's claims, not the code in "
            "isolation: for each finding put to you, AGREE when the cited text supports it, DISAGREE_EVIDENCE with the "
            "file:line and quote that contradicts it, DISAGREE_CONCERN with your doubt and no citation when you have "
            f"no such text, or OUT_OF_SCOPE when it asks for what INTENT does not require, citing the line of "
            f"{INTENT_FILE} or of a text file under {review_flow.ATTACHMENTS_DIR}/ that shows it. A verdict on a "
            "finding needs only the lines it cites. OUT_OF_SCOPE never applies to a P1 in delivered code. Judge each "
            f"P3 note by its id. Disagree when a P3 should be P1 or P2; say which and why{raise_words}. Include the "
            'proposed severity in that disagreement as "severity": "P1" or "P2". Omit severity otherwise. '
            'Only when "approval" is among the ids to judge named below, give one verdict with that id: AGREE, or a '
            "disagreement with your reason. AGREE on the approval is an approval: "
            f"{_FULL_READ[0].lower()}{_FULL_READ[1:]} "
            f"Every citation you give is checked against the files, whatever the verdict.{severity}"
        ),
    }


_V3_WORDS = _role_words(_V3_SEVERITY)
_ROLE_WORDS = _role_words(SEVERITY, RAISE_WORDS)


def brief(
    row: GoalReview,
    names: Sequence[str],
    role: str,
    exchange: int,
    rejected: str | None = None,
    notes: Sequence[str] = (),
    binary: Mapping[str, str] | None = None,
    frozen: Mapping[str, Sequence[str]] | None = None,
    judge: Sequence[str] = (),
    *,
    new_findings: bool = True,
    fix: FixBasis | None = None,
    short: bool = False,
) -> str:
    """The text of a role's task: INTENT, WHAT WAS DONE, its turn and the envelope it ends with, within BRIEF_CHARS.
    ``fix``: a check of the fixes, whose section (``fix_words``) comes before the turn. ``short``: the lists of files
    are cut to SHORT_CHARS each, for a text that is too long with them.
    ``judge``: the ids the critic's verdicts must name (``review_judge.to_judge``), or R's responses (the disputed
    ones); ``new_findings``: whether R's
    later review may add findings (``review_judge.new_findings_allowed``).
    The files are listed, a binary one by what it is (``binary``), a text one by its lines and the read_goal_file calls
    that read it (``frozen``), up to NAMES_SHOWN of them and FILES_CHARS, the rest left to read_goal_file. INTENT and
    the summary are shown and are files to cite; when the text would be too long, they are only named."""
    shown = "".join(f"\nNote: {note}" for note in notes)  # a cut check of the commits
    names = [name for name in names if not name.startswith(review_judge.ATTACHMENTS)]  # listed as the owner's
    listed = 0
    for name in names[:NAMES_SHOWN]:
        what = (binary or {}).get(name)
        if what is None and (lines := (frozen or {}).get(name)) is not None:
            what = read_size(lines)
        line = f"\n- {name}" + (f"\n  ({what})" if what else "")  # the path alone on its line, to read it by
        if len(shown) + len(line) > (SHORT_CHARS if short else FILES_CHARS):
            break
        shown, listed = shown + line, listed + 1
    if listed < len(names):
        shown += (
            f"\n{len(names) - listed} more files: list them with read_goal_file and no path; with a file's path it "
            "reads the file, or says what a binary one is."
        )
    elif not names:
        shown += "\n(none: the work is the summary)"
    words = {LEGACY: _LEGACY_WORDS, FULL_READ: _V2_WORDS, NOTES_READER: _V3_WORDS, READER: _ROLE_WORDS}[reader(row)]
    turn = words[(role, exchange == 1)] if role == "reviewer" else words[("critic", True)]
    if reader(row) == READER:
        turn += f" {NOTHING_RUN}"
    if judge and role == "reviewer":
        turn += f" Answer exactly these in responses: {', '.join(judge)}."
    elif judge:
        turn += f" Judge exactly these: {', '.join(judge)}."
        if review_judge.APPROVAL not in judge:
            turn += f" Give no verdict with id {review_judge.APPROVAL}."
    carried = [f.id for f in fix.carried] if fix is not None else []
    spec = review_judge.envelope_spec(
        role, exchange, str(row.digest), notes_enabled=notes_on(row), new_findings=new_findings, carried=carried
    )
    checked = ""
    if fix is not None:
        work = {n: lines for n, lines in (frozen or {}).items() if n not in (INTENT_FILE, SUMMARY_FILE)}
        checked = fix_words(fix, role, exchange, work, SHORT_CHARS if short else FIX_NAMES_CHARS)
    again = (
        "\n\nYour last run of this turn ended before its report; what it received counts."
        if rejected and rejected.startswith(CONTINUED)
        else f"\n\nYour last try at this turn was rejected: {rejected[:500]}. Correct that; the rules are the same."
        if rejected
        else ""
    )
    tail = (
        f"\nThe frozen files of the work, by their paths, each with the pages of read_goal_file that read it all:"
        f"{shown}{checked}\n\n## YOUR TURN (exchange {exchange} of "
        f"{review_judge.EXCHANGES})\n{turn} The three exchanges of this task and the envelope below replace the round "
        f"count and the output format of the skill you follow.{again}\n\n{spec}"
    )
    lines = texts(row)
    head = (
        f"## INTENT\nThe owner's words, verbatim, citable as the file {INTENT_FILE}. The work is judged against them "
        "and nothing else; neither you nor the team may change them.\n"
    )
    body = "\n".join(lines[INTENT_FILE])
    head_files = owner_files(row, frozen)  # part of INTENT, so both texts show them
    done = (
        f"\n\n## WHAT WAS DONE\nThe lead's summary, citable as the file {SUMMARY_FILE}: a claim to check, not "
        f"evidence.\n"
    )
    summary = "\n".join(lines[SUMMARY_FILE])
    text = head + body + head_files + done + summary + "\n" + tail
    if len(text) > BRIEF_CHARS:  # long words of the owner or the lead: read as files, line by line
        text = head + LONG.format(INTENT_FILE) + head_files + done + LONG.format(SUMMARY_FILE) + "\n" + tail
    if len(text) > BRIEF_CHARS and not short:  # its task could not be written: the review would never start
        return brief(
            row,
            names,
            role,
            exchange,
            rejected,
            notes,
            binary,
            frozen,
            judge,
            new_findings=new_findings,
            fix=fix,
            short=True,
        )
    return text


def so_far(turns: Sequence[GoalReviewTurn]) -> bytes:
    """The review so far, which a turn after the first reads (``SO_FAR``): the accepted envelopes, in order."""
    done = [{"role": t.role, "exchange": t.exchange, "envelope": t.envelope} for t in turns if t.state == "done"]
    return json.dumps(done, ensure_ascii=False, indent=1).encode("utf-8")


# ---- one step ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    """What the unlocked read decided. ``turn``: the running turn it consumed, with its new state, envelope and
    block; ``next``: what comes after; ``held``: a hold instead."""

    review_id: uuid.UUID
    expect: tuple[str, uuid.UUID | None]  # the review's state and the run of its running turn, as read
    turn: tuple[str, dict | None, str | None] | None = None
    next: review_judge.Next | None = None
    attempt: int = 1
    held: Held | None = None
    state: review_judge.State | None = None
    persona: worker_options.Persona | None = None
    model: tuple[str, str] | None = None
    frozen: Mapping[str, Sequence[str]] | None = None
    names: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()  # what the brief adds about the files: each cut check of the commits
    binary: Mapping[str, str] | None = None  # what a role is told of each binary file, by its name
    bound: Mapping[str, str] | None = None  # what a run's reading record is bound to (``manifest``)
    fix: FixBasis | None = None  # a check of the fixes (``fix_basis``)


async def live_review(s: AsyncSession, agent_id: str, goal_id: uuid.UUID) -> GoalReview | None:
    return await s.scalar(
        select(GoalReview)
        .where(GoalReview.agent_id == agent_id, GoalReview.goal_id == goal_id)
        .where(GoalReview.state.in_(review_flow.LIVE))
        .execution_options(populate_existing=True)
    )


async def turns_of(s: AsyncSession, review_id: uuid.UUID) -> list[GoalReviewTurn]:
    order = {"reviewer": 0, "critic": 1}
    rows = list(
        await s.scalars(
            select(GoalReviewTurn)
            .where(GoalReviewTurn.review_id == review_id)
            .execution_options(populate_existing=True)
        )
    )
    return sorted(rows, key=lambda t: (t.loop, t.exchange, order[t.role], t.attempt))


def _report_of(run: Subtask) -> tuple[str, Any]:
    """A run's report as ``review_judge.parse`` takes it: its summary, and its ``review`` field or None."""
    report = run.report_jsonb if isinstance(run.report_jsonb, dict) else {}
    return str(report.get("summary") or run.result or ""), report.get("review")


def _accepted(turns: Sequence[GoalReviewTurn], row: GoalReview) -> list[review_judge.Turn]:
    return [
        review_judge.parse(
            review_judge.MARKER + "\n" + json.dumps(t.envelope),
            role=t.role,
            exchange=t.exchange,
            digest=str(row.digest),
        )
        for t in turns
        if t.state == "done"
    ]


async def plan(db: Any, settings: Any, heart: Any, goal_id: uuid.UUID) -> Step | None:
    """The unlocked read: the goal's live review and what its next step is, or None when there is nothing to do now
    (no live review, a turn still running)."""
    agent_id = settings.agent_id
    async with db.session() as s:
        row = await live_review(s, agent_id, goal_id)
        if row is None:
            return None
        turns = await turns_of(s, row.id)
        running = next((t for t in turns if t.state == "running"), None)
        run = await s.get(Subtask, running.run_id) if running is not None and running.run_id else None
        if running is not None and run is not None and run.status not in TERMINAL:
            return None  # a run with no row is lost: it is read as a failed run below
        items = await frozen_items(s, row)
        checks = await commit_checks(s, row)
        described = unreadable(row)
        notes = tuple(await cut_notes(s, row))
        basis = await fix_basis(s, row, items)
    if _missing_evidence(row, items):
        return None  # ``collect`` checks the commits first
    step = Step(row.id, (row.state, running.run_id if running else None))
    try:
        if reader(row) is None:  # a reader this harness does not know: never judged by another's rules
            raise Held("reviewer_unavailable", "the review was frozen under a reader this harness does not know")
        if (problem := unreadable_problem(row)) is not None:  # checked at every step: never a pass on it
            raise Held("reviewer_unavailable", problem)
        binary: dict[str, str] = {}
        frozen = await asyncio.to_thread(read_frozen, settings.workspace_dir, items, binary, 1, described)
        if (problem := unreadable_problem(row, frozen)) is not None:  # every file frozen as text was read as text
            raise Held("reviewer_unavailable", problem)
        work, bound = frozen, manifest(items, texts(row))  # the frozen text files: what an approval must have read
        frozen = {**frozen, **texts(row)}
        forced = harness_findings(row, checks, frozen)
        if row.skill_id is None:
            persona = await pin_skill(heart, settings)
            model = choose_model(settings, frozen)
        else:
            persona = await pinned_skill(heart, settings, row)
            model = (str(row.model), str(row.model_reason or ""))
            if (problem := worker_options.model_problem(settings, model[0])) is not None or not worker_options.usable(
                settings
            ):
                raise Held("reviewer_unavailable", problem or worker_options.off_reason())
    except Held as held:
        return replace(step, held=held, turn=_failed_turn(running, str(held)))
    names = tuple(name for name, _, _ in items)
    step = replace(
        step,
        persona=persona,
        model=model,
        frozen=frozen,
        names=names,
        notes=notes,
        binary=binary,
        bound=bound,
        fix=basis,
    )
    accepted = _accepted(turns, row)
    notes_enabled = notes_on(row)
    carried, scope = (basis.carried, fix_scope(work, basis)) if basis is not None else ((), None)

    def replayed() -> review_judge.State:
        return review_judge.replay(accepted, frozen, forced, notes_enabled=notes_enabled, carried=carried, scope=scope)

    state = replayed()
    done = [(t.role, t.exchange) for t in turns if t.state == "done"]
    runs = len(turns)

    def owing(role: str) -> tuple[dict[str, Sequence[str]], dict[str, list]]:
        """What ``role`` must have been shown and has not been (nothing for a review frozen before this check)."""
        if not reading_checked(row):
            return {}, {}
        files = required(work, texts(row))
        return files, owed(files, with_earlier(credited(row, turns, role, bound), read_before(files, basis, role)))

    def shown(nxt: review_judge.Next) -> tuple[str, ...]:
        """For the brief of the role run next: what its earlier runs of this review were already shown, which counts."""
        if nxt.kind != "run" or not reading_checked(row):
            return ()
        before = read_before(required(work, texts(row)), basis, nxt.role)
        if not credited(row, turns, nxt.role, bound) and not before:
            return ()
        files, missing = owing(nxt.role)
        if not missing and before:
            return (
                "every frozen file was shown to your role whole, in this review's runs or, unchanged, in the earlier "
                "review's: that reading counts.",
            )
        if not missing:
            return ("your earlier runs of this review were shown every frozen file whole: that reading counts.",)
        if before:
            return (
                "the unchanged files your role read whole in the earlier review count as read; not yet: "
                f"{owed_words(files, missing)}.",
            )
        return (
            "your earlier runs of this review were shown part of the frozen files; not yet: "
            f"{owed_words(files, missing)}.",
        )

    unread_held = Held("reviewer_unavailable", "an approval was given before every frozen file was read whole")
    # A run that read on, ended before its report (CONTINUED) or sent back unread having been sent text no earlier run
    # of its role was (UNREAD), reads the work and judges nothing: it counts toward READING_RUNS_MAX, never
    # ROLE_RUNS_MAX, so no work is too long to review. A run sent back unread with nothing new read counts as a role
    # run; when such runs used up the role runs and the judge still wants one, that is the review's means, a hold, never
    # _cap's verdict.
    reads = [
        t
        for at, t in enumerate(turns)
        if t.state == "failed"
        and (
            (t.block or "").startswith(CONTINUED)
            or (t.block or "").startswith(UNREAD)
            and newly_credited(row, turns[: at + 1], t, bound)
        )
    ]
    runs -= len(reads)
    reading = any(t.state == "failed" and (t.block or "").startswith(UNREAD) and t not in reads for t in turns)
    read_out = Held("reviewer_unavailable", f"the review's {ROLE_RUNS_MAX} role runs were used up reading the work")
    read_on = Held("reviewer_unavailable", f"the work was not read whole in {READING_RUNS_MAX} runs that read on")

    def finish(nxt: review_judge.Next, turn: tuple | None = None) -> Step:
        """A provisional pass can leave the other role owing pages. Give that role its next reading turn."""
        extra = ()
        if nxt.kind == "pass":
            for role in ("reviewer", "critic"):
                files, missing = owing(role)
                if not missing:
                    continue
                exchange = 1 + max((t.exchange for t in turns if t.role == role), default=0)
                if (
                    not notes_enabled
                    or runs >= ROLE_RUNS_MAX
                    or len(reads) >= READING_RUNS_MAX
                    or exchange > review_judge.EXCHANGES
                ):
                    return replace(step, turn=turn, held=unread_held)
                nxt = review_judge.Next("run", role, exchange)
                ask = (
                    'judge "approval"'
                    if role == "critic"
                    else "approve or report new cited findings with fresh IDs. Send no responses"
                )
                extra = (f"Finish reading before you {ask}. {owed_words(files, missing)}.",)
                break
        return replace(step, turn=turn, state=state, next=nxt, notes=(*notes, *extra, *shown(nxt)))

    if running is None:  # nothing ran yet, or a turn to start after a crash between two steps
        nxt = review_judge.decide(state, done)
        if nxt.kind == "run" and runs >= ROLE_RUNS_MAX:
            if reading:
                return replace(step, held=read_out)
            nxt = _cap(state)
        if row.state == "queued" and nxt.kind == "run" and turns and turns[-1].state == "failed":
            last = turns[-1]
            retry = review_judge.Next("run", last.role, last.exchange)
            return replace(step, state=state, next=retry, attempt=last.attempt + 1,
                           turn=("failed", None, last.block), notes=(*notes, *shown(retry)))
        return finish(nxt)
    ok = run is not None and run.status == "completed" and run.final_outcome == "completed"
    # an approval refused because the role was not shown every frozen file whole: here, or by its report's check in a
    # run that then ended with no report
    unread = (
        not ok
        and isinstance(running.coverage, dict)
        and running.coverage.get(REFUSED) is True
        and bool(owing(running.role)[1])
    )
    why = (
        "its run is gone"
        if run is None
        else "the run ended without calling submit_final_report: send your report with that tool"
        if run.final_outcome == "incomplete_no_terminal" and not unread  # one refused unread did send its report
        else f"the run ended {run.status}" + (f" ({run.final_outcome})" if run.final_outcome else "")
    )
    if ok and run is not None:
        try:
            said, review = _report_of(run)
            parsed = review_judge.parse(
                said, role=running.role, exchange=running.exchange, digest=str(row.digest), review=review
            )
            what = approves(parsed, notes_enabled=notes_enabled)
            if what is not None and (owe := owing(running.role))[1]:
                unread = True
                raise review_judge.Malformed(owed_problem(what, *owe))
            review_judge.apply(state, parsed, frozen)
            nxt = review_judge.decide(state, [*done, (running.role, running.exchange)])
            # Agreeing with a P3 or withdrawing the last blocker can approve without an explicit approval verdict.
            if (nxt.kind == "pass" or state.to_audit == [review_judge.APPROVAL]) and (owe := owing(running.role))[1]:
                unread = True
                state = replayed()
                raise review_judge.Malformed(owed_problem("passed the work with notes", *owe))
        except review_judge.Malformed as e:
            ok, why = False, str(e)
        else:
            if nxt.kind == "run" and runs >= ROLE_RUNS_MAX:
                if reading:
                    return replace(step, turn=("done", parsed.model_dump(), None), held=read_out)
                nxt = _cap(state)
            return finish(nxt, ("done", parsed.model_dump(exclude_unset=True), None))
    if run is not None and (run.error or "").startswith(f"{team_task.ReviewRunEnded.__name__}:"):
        # Not a failure: a fresh run reads on from what this one received. One that received nothing new would loop.
        why = f"the {running.role}'s run ended before its report: {run.error.split(':', 1)[1].strip()}"
        if len(reads) >= READING_RUNS_MAX or not newly_credited(row, turns, running, bound):
            return replace(step, turn=("failed", None, why[:2000]), held=Held("reviewer_unavailable", why[:2000]))
        again = review_judge.Next("run", running.role, running.exchange)
        turn = ("failed", None, (CONTINUED + why)[:2000])
        return replace(
            step, turn=turn, state=state, next=again, attempt=running.attempt + 1, notes=(*notes, *shown(again))
        )
    # A run sent back unread is no failed try: the role reads on in its next run, bounded by the run caps only. Out of
    # runs it is a hold, the review's means, never a verdict; its reason names no file (it reaches the journal).
    why = f"{UNREAD}{why}" if unread else why
    tries = (CONTINUED, UNREAD)  # blocks of runs that are no failed try
    failed = (not unread) + sum(
        1 for t in turns if t.role == running.role and t.state == "failed" and not (t.block or "").startswith(tries)
    )
    if unread and newly_credited(row, turns, running, bound):  # it read on: no role run
        if len(reads) >= READING_RUNS_MAX:
            return replace(step, turn=("failed", None, why[:2000]), held=read_on)
        runs -= 1
    if runs >= ROLE_RUNS_MAX and unread:
        return replace(step, turn=("failed", None, why[:2000]), held=unread_held)
    if failed > RETRIES:
        held = Held("reviewer_unavailable", f"the {running.role} failed twice in this review: {why}")
        return replace(step, turn=("failed", None, why[:2000]), held=held)
    if runs >= ROLE_RUNS_MAX:
        if reading:
            return replace(step, turn=("failed", None, why[:2000]), held=read_out)
        return finish(_cap(state), ("failed", None, why[:2000]))
    again = review_judge.Next("run", running.role, running.exchange)
    return replace(
        step,
        turn=("failed", None, why[:2000]),
        state=state,
        next=again,
        attempt=running.attempt + 1,
        notes=(*notes, *shown(again)),
    )


def _cap(state: review_judge.State) -> review_judge.Next:
    """Exhausting the role runs uses the same decision as the final exchange."""
    return review_judge.outcome(state)


def _failed_turn(running: GoalReviewTurn | None, why: str) -> tuple[str, None, str] | None:
    return None if running is None else ("failed", None, why[:2000])


async def advance(db: Any, settings: Any, heart: Any, store: Any, goal_id: uuid.UUID) -> str | None:
    """One step of the goal's live review. Returns what it did, or None for nothing. Never runs while the switch is
    off, the goal is not active or has an owner request, or no session of the goal is open: it waits."""
    if not review_flow.enabled(settings):
        return None
    step = await plan(db, settings, heart, goal_id)
    if step is None:
        return None
    started: uuid.UUID | None = None
    woke: continuation.ResultRecorded | None = None
    cancel: uuid.UUID | None = None
    async with db.session() as s:
        locked = await _lock(s, settings.agent_id, goal_id, step.review_id)
        if locked is None:
            return None
        session, goal, cycle, row = locked
        turns = await turns_of(s, row.id)
        running = next((t for t in turns if t.state == "running"), None)
        if (row.state, running.run_id if running else None) != step.expect:
            return None  # another step published meanwhile
        if goal.state != "active" or goal.pending_request is not None:
            return None
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        stale = await review_flow.stale_reason(s, settings, row, goal, cycle)
        if not review_flow.enabled(settings):  # read again after every await before this step publishes
            return None
        if stale is None and isinstance(step.held, CopyDamaged):
            stale = str(step.held)  # restored since the plan read it, but this step read damaged bytes: never a hold
        if stale is not None:
            woke, cancel = await _go_stale(s, settings, store, session, row, running, stale, now)
            said = f"stale: {stale}"
        else:
            if running is not None and step.turn is not None:
                running.state, running.envelope, running.block = step.turn
                running.updated_at = now
            if row.skill_id is None and step.persona is not None and step.model is not None:
                row.skill_id, row.skill_version = step.persona.id, step.persona.version
                row.skill_hash = _hash(step.persona.body)
                row.model, row.model_reason = step.model
            last = running.run_id if running is not None else None
            if step.held is not None:
                woke = await _outcome(s, settings, store, goal, cycle, row, session, last, "held", step.held, now)
                said = f"held: {step.held.code}"
            elif step.next is not None and step.next.kind == "run":
                try:
                    started = await _start_role(db, s, settings, heart, store, goal, row, session, step, turns)
                except SwitchedOff:
                    return None  # nothing of it is committed
                except NextSession as short:
                    said = f"Review deferred to next session ({short}). End this session. No owner action needed."
                    row.state, row.updated_at = "invalid", now  # release this root, keep the frozen work and turns
                    row.verdict = {"outcome": "deferred", "session": session.n, "reason": str(short)}
                    store.add_journal_row(s, goal.id, "state", said, actor="chain", session_n=session.n,
                                          evidence=[f"review:{row.id}"])
                    woke = await _wake(s, settings, last, "Review deferred", said, row.id)
                except Held as held:
                    woke = await _outcome(s, settings, store, goal, cycle, row, session, last, "held", held, now)
                    said = f"held: {held.code}"
                else:
                    if row.state == "queued":
                        row.state = "running"
                    row.updated_at = now
                    if last is not None:
                        await _close_quietly(s, settings, last)
                    said = f"started the {step.next.role}, exchange {step.next.exchange}"
            elif step.next is not None:
                woke = await _outcome(s, settings, store, goal, cycle, row, session, last, step.next.kind, step, now)
                said = step.next.kind
            else:
                return None
        # Out of time while it waited, or switched off while the step was made (the switch read after the last await):
        # none of it is committed, and the close ends an ended root's review.
        if await _root_ended(s, settings.agent_id, session) or not review_flow.enabled(settings):
            return None
        await s.commit()
    if cancel is not None:
        try:
            await heart.subtasks.cancel(cancel)
        except Exception:
            logger.warning("review: the stale run %s was not cancelled", cancel, exc_info=True)
    if woke is not None:
        await heart.result_inbox._emit_result_ready(woke)
    logger.info("review %s: %s%s", step.review_id, said, f" (run {started})" if started else "")
    return said


async def collect(
    db: Any, settings: Any, heart: Any, store: Any, goal_id: uuid.UUID, *, check_now: bool = True
) -> str | None:
    """Before the first role of a live review whose candidate names commits: the harness checks them in the goal's box
    (``team_task.commit_evidence``) and freezes what git printed, so a role reads it and runs nothing. A SHA the code
    host does not have is written there as a fact for the reviewer. When the box cannot check them, that review is
    held (reviewer_unavailable, ``give_up``), never run without them. Called by the driver only: it waits on the box,
    outside every lock; ``check_now`` False: a review that needs the box waits for a later tick. Returns what it did
    once it asked the box, else None. Raises team_task.EvidenceBusy, for the driver's next tick."""
    if not review_flow.enabled(settings):
        return None
    async with db.session() as s:
        row = await live_review(s, settings.agent_id, goal_id)
        if row is None or not _missing_evidence(row, await frozen_items(s, row)):
            return None
        goal = await s.get(Goal, goal_id)
        if goal is None or goal.state != "active" or goal.pending_request is not None:
            return None
    if not check_now:
        return None
    check = team_task.commit_evidence()
    try:
        if check is None:
            raise team_task.EvidenceUnavailable("this server has no sandbox")
        texts = await check(goal, row.request["commits"])
    except team_task.EvidenceUnavailable as e:
        why = f"its commits could not be checked: {e}"
        said = await give_up(db, settings, heart, store, goal_id, why, review_id=row.id, run_id=None)
        return said or "the check of the commits failed, for a review that went on meanwhile"
    folder, items = await asyncio.to_thread(_write_evidence, settings.workspace_dir, row, [c.text for c in texts])
    kept = False
    try:
        async with db.session() as s:
            locked = await _lock(s, settings.agent_id, goal_id, row.id)
            if (
                locked is None
                or not review_flow.enabled(settings)  # read again after the box and the write
                or locked[1].state != "active"
                or locked[1].pending_request is not None
                or not _missing_evidence(locked[3], await frozen_items(s, row))
            ):
                return "checked the commits, for a review that went on meanwhile"
            for item, found in zip(review_flow.item_rows(settings.agent_id, row.id, items), texts, strict=True):
                item.role, item.original_path, item.producer = "source", None, {"commits": found.shas, "cut": found.cut}
                s.add(item)
            if await _root_ended(s, settings.agent_id, locked[0]) or not review_flow.enabled(settings):
                return "checked the commits, for a review that went on meanwhile"  # out of time or off: none kept
            await s.commit()
            kept = True
    finally:
        if not kept:
            await asyncio.to_thread(review_flow.remove_folder, Path(settings.workspace_dir).resolve(), folder)
    logger.info("review %s: checked %d commit range(s)", row.id, len(items))
    return "checked the commits"


async def give_up(
    db: Any,
    settings: Any,
    heart: Any,
    store: Any,
    goal_id: uuid.UUID,
    why: str,
    *,
    review_id: uuid.UUID,
    run_id: uuid.UUID | None,
) -> str | None:
    """The review ``review_id`` whose step kept failing for a reason no step names: held as reviewer_unavailable, the
    lead told, its running role cancelled. Only that candidate, while its running role is still ``run_id`` (None: it
    has none), the switch is on and the goal is active with no owner request; when its work changed meanwhile it goes
    stale instead, never held. Returns what it did ("held: reviewer_unavailable" or "stale: ..."), or None."""
    cancel: uuid.UUID | None = None
    async with db.session() as s:
        locked = await _lock(s, settings.agent_id, goal_id, review_id)
        if locked is None:
            return None
        session, goal, cycle, row = locked
        running = next((t for t in await turns_of(s, row.id) if t.state == "running"), None)
        if (running.run_id if running is not None else None) != run_id:
            return None  # a step moved it on meanwhile
        if goal.state != "active" or goal.pending_request is not None:
            return None
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        stale = await review_flow.stale_reason(s, settings, row, goal, cycle)
        if not review_flow.enabled(settings):
            return None
        if stale is not None:
            woke, cancel = await _go_stale(s, settings, store, session, row, running, stale, now)
            said = f"stale: {stale}"
        else:
            if running is not None:
                running.state, running.block, running.updated_at = "failed", why[:2000], now
                cancel = running.run_id
            woke = await _outcome(
                s, settings, store, goal, cycle, row, session, cancel, "held", Held("reviewer_unavailable", why), now
            )
            said = "held: reviewer_unavailable"
        if await _root_ended(s, settings.agent_id, session) or not review_flow.enabled(settings):
            return None  # out of time or switched off meanwhile (read after the last await): nothing held or paused
        await s.commit()
    if cancel is not None:
        try:
            await heart.subtasks.cancel(cancel)
        except Exception:
            logger.warning("review: the run %s was not cancelled", cancel, exc_info=True)
    if woke is not None:
        await heart.result_inbox._emit_result_ready(woke)
    return said


async def _go_stale(
    s: AsyncSession,
    settings: Any,
    store: Any,
    session: GoalSession,
    row: GoalReview,
    running: GoalReviewTurn | None,
    why: str,
    now: datetime,
) -> tuple[continuation.ResultRecorded | None, uuid.UUID | None]:
    """The review stopped unjudged, its work changed under it (never a failure): its running turn is late, the journal
    says so, and the lead is told. Returns the result to emit and the run to cancel after the commit."""
    row.state, row.updated_at = "stale", now
    store.add_journal_row(
        s,
        row.goal_id,
        "state",
        f"Review of candidate {row.generation}: stale, {why}"[:500],
        actor="chain",
        session_n=session.n,
        evidence=[f"review:{row.id}"],
    )
    cancel = None
    if running is not None:
        running.state, running.block, running.updated_at = "late", why[:2000], now
        cancel = running.run_id
    woke = await _wake(
        s,
        settings,
        cancel,
        f"Review of candidate {row.generation}: stale",
        f"The review of candidate {row.generation} stopped unjudged: {why}. Call ready_for_review again when the work "
        "is ready.",
        row.id,
    )
    return woke, cancel


async def retire(db: Any, settings: Any) -> int:
    """With the switch off, or for a goal that ended, a live review ends ``invalid``: no new role runs, late replies
    count for nothing, and no PASS is made. Returns how many."""
    ended = select(Goal.id).where(Goal.agent_id == settings.agent_id, Goal.state.in_(("done", "failed", "cancelled")))
    async with db.session() as s:
        live = select(GoalReview).where(
            GoalReview.agent_id == settings.agent_id, GoalReview.state.in_(review_flow.LIVE)
        )
        if review_flow.enabled(settings):
            live = live.where(GoalReview.goal_id.in_(ended))
        rows = list(await s.scalars(live.with_for_update(skip_locked=True)))
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        for row in rows:
            row.state, row.updated_at = "invalid", now
            row.verdict = {
                "outcome": "invalid",
                "why": "switched off" if not review_flow.enabled(settings) else "ended",
            }
        await s.commit()
    return len(rows)


async def resume_deferred(s, settings, session):
    """On publication of a new team root, queue the same candidate. advance checks its freshness again."""
    if not session.team or not review_flow.enabled(settings):
        return
    goal = await s.get(Goal, session.goal_id, with_for_update=True)
    if goal.state != "active" or goal.pending_request in ("cancel", "stop"):
        return
    cycle = await review_flow.current_cycle(s, settings.agent_id, goal.id)
    if not cycle or cycle.state != "open" or cycle.sched_date != session.sched_date:
        return
    row = await review_flow.latest_review(s, cycle)
    if not row or row.state != "invalid" or row.rev != cycle.rev:
        return
    deferred = row.verdict or {}
    if deferred.get("outcome") == "deferred" and deferred["session"] < session.n:
        row.state, row.verdict, row.decided_at = "queued", None, None


async def end_with_session(s: AsyncSession, settings: Any, goal_id: uuid.UUID, now: datetime, *, why: str) -> int:
    """The goal's session ended (cancelled, expired), or ran past its root's deadline, while its review was live: the
    review ends ``invalid``, in the close's transaction (the session and goal rows are locked first), never live with
    no session. ``sweep_late`` settles a running role. Returns how many."""
    rows = list(
        await s.scalars(
            select(GoalReview)
            .where(GoalReview.agent_id == settings.agent_id, GoalReview.goal_id == goal_id)
            .where(GoalReview.state.in_(review_flow.LIVE))
            .with_for_update()
        )
    )
    for row in rows:
        row.state, row.updated_at = "invalid", now
        row.verdict = {"outcome": "invalid", "why": why}
        await _unwatch(s, settings, row.id)  # ended with no one to tell: never holds a root open
    return len(rows)


async def sweep_late(db: Any, settings: Any, heart: Any) -> int:
    """The role runs still running for a review that is no longer live (its work changed, the switch went off, the
    goal ended): each turn marked late, the lead told once in its run's intention (or the intention closed when its
    session ended), its run cancelled. Returns how many."""
    async with db.session() as s:
        late = list(
            await s.scalars(
                select(GoalReviewTurn)
                .join(GoalReview, GoalReview.id == GoalReviewTurn.review_id)
                .where(
                    GoalReviewTurn.agent_id == settings.agent_id,
                    GoalReviewTurn.state == "running",
                    GoalReview.state.notin_(review_flow.LIVE),
                )
                .with_for_update(of=GoalReviewTurn, skip_locked=True)
            )
        )
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        woke = []
        for turn in late:
            turn.state, turn.block, turn.updated_at = "late", "the review ended before this turn did", now
            recorded = await _wake(
                s,
                settings,
                turn.run_id,
                "Review: ended",
                "The review ended before its result (the work changed, the review was switched off, or the goal "
                "ended). Nothing passed. Call ready_for_review again when the work is ready.",
                turn.review_id,
            )
            woke += [recorded] if recorded is not None else []
        await s.commit()
    for recorded in woke:
        await heart.result_inbox._emit_result_ready(recorded)
    for turn in late:
        try:
            await heart.subtasks.cancel(turn.run_id)
        except Exception:
            logger.warning("review: the late run %s was not cancelled", turn.run_id, exc_info=True)
    return len(late)


async def _root_ended(s: AsyncSession, agent_id: str, session: GoalSession) -> bool:
    """Whether the session's root is cancelled, expired or past its deadline by the database's clock, marker or not.
    Read on entry (``_lock``) and again just before a step commits, so a deadline that passed while it waited on a lock
    publishes nothing. shortcut: no root lock, a cancel can still land between that read and the commit; the deadline
    is a time budget and a verdict on unchanged frozen work is not unsafe (owner ruling, Codex round 4)."""
    ended = or_(
        Intention.root_cancelled_at.is_not(None),
        Intention.root_expired_at.is_not(None),
        Intention.deadline <= func.clock_timestamp(),
    )
    return bool(
        await s.scalar(select(exists().where(Intention.agent_id == agent_id, Intention.id == session.root_id, ended)))
    )


async def _lock(
    s: AsyncSession, agent_id: str, goal_id: uuid.UUID, review_id: uuid.UUID, *, live: bool = True
) -> tuple[GoalSession, Goal, GoalReviewCycle, GoalReview] | None:
    """The goal's open session, the goal, its current cycle and the review (``live``: a live one), each FOR UPDATE, in
    that order. None as well when the session's root is cancelled, expired or past its deadline, marker or not: no
    step of its review publishes then, and the session's close ends it (driver ``_close``)."""
    session = await s.scalar(
        select(GoalSession)
        .where(GoalSession.agent_id == agent_id, GoalSession.goal_id == goal_id, GoalSession.ended_at.is_(None))
        .order_by(GoalSession.started_at.desc())
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if session is None or session.root_id is None:
        return None
    if await _root_ended(s, agent_id, session):
        return None
    goal = await s.scalar(
        select(Goal)
        .where(Goal.id == goal_id, Goal.agent_id == agent_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    cycle = await review_flow.current_cycle(s, agent_id, goal_id)
    row = await s.scalar(
        select(GoalReview)
        .where(GoalReview.id == review_id, GoalReview.agent_id == agent_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if goal is None or cycle is None or row is None or row.cycle_n != cycle.n:
        return None
    if live and row.state not in review_flow.LIVE:
        return None
    return session, goal, cycle, row


async def watch(s: AsyncSession, settings: Any, goal: Goal, session: GoalSession, review_id: uuid.UUID) -> None:
    """At the freeze, in its transaction: the review's own pending intention under the session's root, so the root
    stays open and a stale or held outcome before the first role run reaches the lead (``_wake``), once. Handed over
    to the first role run's intention when that starts (``_start_role``); ``settle`` closes one left behind."""
    spec = intentions.with_bounds(
        IntentionSpec(
            intent=intentions.intent_line(f"Goal {format_short_id(goal.short_id)}, review of the work"),
            origin_kind="continuation",
            parent_id=session.root_id,
            origin_session_id=f"{continuation.INTENT_SESSION_PREFIX}{session.root_id}",
            origin_channel=goal.origin_channel,
            origin_authority=AUTHORITY_INTERNAL,
        ),
        settings,
    )
    if spec is None or session.root_id is None:
        return
    prepared = await intentions.prepare_intention(s, settings.agent_id, replace(spec, limits=None))
    await intentions.insert_prepared(
        s, settings.agent_id, prepared, source_kind=intentions.SOURCE_REVIEW, source_id=review_id
    )


async def _unwatch(s: AsyncSession, settings: Any, review_id: uuid.UUID) -> None:
    await intentions.close_for_source(
        s,
        settings.agent_id,
        intentions.SOURCE_REVIEW,
        review_id,
        reason=continuation.close_reason_for(settings),
        with_result=False,
    )


async def settle(db: Any, settings: Any, heart: Any, store: Any) -> int:
    """The review intentions still pending for a review that is no longer live and was ended by no step of its own
    (a task given out, the switch off, the session ended): a stale one with no role run, the newest of its goal, tells
    the lead once (``_wake``); any other is closed quietly, so it never holds its root open. Each is decided under the
    writers' locks (``_lock``), so a candidate frozen meanwhile is seen. Returns how many."""
    newer = aliased(GoalReview)
    watched = and_(
        Intention.agent_id == settings.agent_id,
        Intention.source_kind == intentions.SOURCE_REVIEW,
        Intention.source_id == cast(GoalReview.id, Text),
        Intention.state == continuation.STATE_PENDING,
    )
    async with db.session() as s:
        found = (
            await s.execute(
                select(GoalReview.goal_id, GoalReview.id)
                .join(Intention, watched)
                .where(GoalReview.agent_id == settings.agent_id, GoalReview.state.notin_(review_flow.LIVE))
                .order_by(GoalReview.frozen_at)
                .limit(SETTLE_PER_TICK)
            )
        ).all()
    woke = []
    for goal_id, review_id in found:
        async with db.session() as s:
            locked = await _lock(s, settings.agent_id, goal_id, review_id, live=False)
            row = await s.scalar(
                select(GoalReview).join(Intention, watched).where(GoalReview.id == review_id).with_for_update()
            )
            if row is None or row.state in review_flow.LIVE:
                continue  # settled, or not ended, meanwhile
            ran = await s.scalar(select(exists().where(GoalReviewTurn.review_id == row.id)))
            later = await s.scalar(
                select(exists().where(newer.goal_id == row.goal_id, newer.frozen_at > row.frozen_at))
            )
            if locked is not None and row.state == "stale" and not ran and not later:
                body = (
                    f"The review of candidate {row.generation} stopped unjudged: the work changed after it was frozen. "
                    "Call ready_for_review again when the work is ready."
                )
                store.add_journal_row(
                    s, row.goal_id, "state", body, actor="chain", session_n=locked[0].n, evidence=[f"review:{row.id}"]
                )
                recorded = await _wake(s, settings, None, f"Review of candidate {row.generation}: stale", body, row.id)
                woke += [recorded] if recorded is not None else []
            else:
                await _unwatch(s, settings, row.id)
            await s.commit()
    for recorded in woke:
        await heart.result_inbox._emit_result_ready(recorded)
    return len(found)


async def _close_quietly(s: AsyncSession, settings: Any, run_id: uuid.UUID | None) -> None:
    if run_id is not None:
        await intentions.close_for_source(
            s, settings.agent_id, intentions.SOURCE_SUBTASK, run_id, reason=continuation.close_reason_for(settings)
        )


async def _start_role(
    db: Any,
    s: AsyncSession,
    settings: Any,
    heart: Any,
    store: Any,
    goal: Goal,
    row: GoalReview,
    session: GoalSession,
    step: Step,
    turns: Sequence[GoalReviewTurn],
) -> uuid.UUID:
    """The next role's task, its run and its turn, in the caller's transaction. Raises Held, or SwitchedOff."""
    from nous.goals.team_tools import COORDINATOR_MIN, COORDINATOR_SHARE, TeamTools
    from nous.goals.team_work import task_text, tasks_of
    from nous.goals.tools import GoalSessionRef
    from nous.judge.brief_judge import text_hash

    assert step.next is not None and step.persona is not None and step.model is not None and step.frozen is not None
    if len(turns) >= ROLE_RUNS_MAX + READING_RUNS_MAX:  # every run counts here: ``plan`` tells the two kinds apart
        raise Held("unresolved", f"the review used its {ROLE_RUNS_MAX + READING_RUNS_MAX} runs")
    role, exchange, attempt = step.next.role, step.next.exchange, step.attempt
    model = step.model[0]
    ref = GoalSessionRef(goal.id, session.id, session.n, session.root_id, session.started_at, team=True)
    tools = TeamTools(db, settings, heart, store, ref, arrival_n=0, deadline=0.0)
    views = await tasks_of(s, settings.agent_id, session.id)
    numbers = await tools._numbers(s, session, goal, views)
    if not review_flow.enabled(settings):  # read after the budget: switched off, no role and no no_capacity hold
        raise SwitchedOff()
    share = max(int(goal.session_budget * COORDINATOR_SHARE), COORDINATOR_MIN)
    cap = min(review_task_cap(goal, settings), goal.session_budget - share, goal.day_budget)
    if numbers.goal_left < cap:
        remaining = cap * (2 if role == "reviewer" else 1) + share
        extra = remaining - numbers.goal_left
        held = Held("no_capacity", no_capacity_why(numbers.goal_left, goal, remaining))
        held.required_total = goal.total_budget + extra
        raise held
    if numbers.day_left < cap:
        raise NextSession("daily budget")
    if numbers.left < cap:
        raise NextSession("session budget")
    rejected = step.turn[2] if step.attempt > 1 and step.turn is not None else None
    judge: Sequence[str] = ()
    if step.state is not None:  # the ids the role's turn must name, as its check expects
        judge = review_judge.to_judge(step.state) if role == "critic" else list(step.state.disputed)
    adds = role != "reviewer" or step.state is None or review_judge.new_findings_allowed(step.state)
    text = brief(
        row,
        step.names,
        role,
        exchange,
        rejected,
        step.notes,
        step.binary or {},
        step.frozen,
        judge,
        new_findings=adds,
        fix=step.fix,
    )
    carried = [f.id for f in step.fix.carried] if step.fix is not None else []
    title = f"Review of candidate {row.generation}: {role}, exchange {exchange}"
    typed = notes_on(row)  # its report has the ``review`` field; an older review keeps the summary's block
    done_when = (
        "The report you submit with submit_final_report has your envelope in its `review` field."
        if typed
        else f"The summary you submit with submit_final_report ends with the {review_judge.MARKER} block."
    )
    n = max((v.task.n for v in views), default=0) + 1
    digest = text_hash(
        goal_title=goal.title,
        goal_done_when=goal.done_when,
        brief=text,
        title=title,
        done_when=done_when,
        member=role,
        tools=TOOLS,
        role_id=str(step.persona.id),
        role_version=step.persona.version,
        model=model,
        input_digests=[],
    )
    task = TeamTask(
        id=uuid.uuid4(),
        purpose=TASK_PURPOSE,
        agent_id=settings.agent_id,
        goal_id=goal.id,
        session_id=session.id,
        root_id=session.root_id,
        n=n,
        assign_key=f"review:{row.id}:{exchange}:{role}:{attempt}",
        member=role,
        side="neither",
        title=title,
        brief=text,
        done_when=done_when,
        persona_id=step.persona.id,
        persona_name=step.persona.name,
        persona_version=step.persona.version,
        model=model,
        tools=list(TOOLS),
        inputs=[],
        after=[],
        token_cap=cap,
        text_hash=digest,
        cycle_n=row.cycle_n,
    )
    stamp = team_task.build_stamp(team_task.TeamTask(task.id, session.root_id, n, task.token_cap))
    spec = intentions.with_bounds(
        IntentionSpec(
            intent=intentions.intent_line(f"Goal {format_short_id(goal.short_id)}, review, {role} {exchange}"),
            origin_kind="continuation",
            parent_id=session.root_id,
            origin_session_id=f"{continuation.INTENT_SESSION_PREFIX}{session.root_id}",
            origin_channel=goal.origin_channel,
            origin_authority=AUTHORITY_INTERNAL,
        ),
        settings,
    )
    run = await heart.subtasks.create(
        task=task_text(member=role, title=title, brief=text, done_when=done_when),
        priority="low",
        timeout=min(team_task.BOX_SECONDS, settings.subtask_max_timeout),  # a box member's time: it reads all the work
        notify=False,
        model=model,
        metadata={
            **worker_options.build_stamp(step.persona, TOOLS),
            **stamp,
            team_task.REVIEW_KEY: str(row.id),
            team_task.REVIEW_CHECKED_KEY: reading_checked(row),
            **(
                {
                    team_task.REVIEW_SCHEMA_KEY: review_judge.envelope_schema(
                        role, exchange, str(row.digest), judge, new_findings=adds, carried=carried
                    )
                }
                if typed
                else {}
            ),
            "max_attempts": 1,
        },
        intention=replace(spec, limits=None) if spec is not None else None,
        session=s,
    )
    await _unwatch(s, settings, row.id)  # handed over: the role's run now holds the root open and carries the result
    task.run_id = run.id
    s.add(task)
    await s.flush()
    if (task.purpose, task.run_id, task.goal_id, task.cycle_n) != ("review", run.id, row.goal_id, row.cycle_n):
        raise RuntimeError("a review turn binds only its own review task and run")  # never: the rows were made here
    s.add(
        GoalReviewTurn(
            agent_id=settings.agent_id,
            review_id=row.id,
            goal_id=row.goal_id,
            cycle_n=row.cycle_n,
            loop=1,
            exchange=exchange,
            role=role,
            attempt=attempt,
            task_id=task.id,
            run_id=run.id,
            state="running",
            coverage=(  # what its brief shows of INTENT and SUMMARY: counted once a request of the run succeeds
                {**binding(row, role, run.id, step.bound), "staged": brief_staged(row, text), "read": {}}
                if reading_checked(row) and step.bound is not None
                else None
            ),
        )
    )
    store.add_journal_row(
        s,
        goal.id,
        "state",
        f"Review of candidate {row.generation}: the {role} started, exchange {exchange}",
        actor="chain",
        session_n=session.n,
        evidence=[f"subtask:{run.id}"],
    )
    return run.id


# ---- the outcome -------------------------------------------------------------------------------------------------


def _finding_lines(state: review_judge.State, ids: Sequence[str]) -> list[str]:
    out = []
    for fid in ids:
        f = state.findings.get(fid)
        if f is not None:
            # One line, collapsed after redaction: a claim cannot start a line of its own.
            line = lead_text(f"- {fid} ({f.severity}) {f.file}:{f.line}: {f.claim}", FINDING_CHARS)
            out.append(" ".join(line.split()))
    return out


async def _outcome(
    s: AsyncSession,
    settings: Any,
    store: Any,
    goal: Goal,
    cycle: GoalReviewCycle,
    row: GoalReview,
    session: GoalSession,
    last_run: uuid.UUID | None,
    kind: str,
    detail: Any,
    now: datetime,
) -> continuation.ResultRecorded | None:
    """Write the outcome: the review's state and verdict, a hold when there is one, the journal, and the lead's one
    result in the harness's words (into the last run's intention)."""
    state: review_judge.State | None = getattr(detail, "state", None)
    upheld = [*state.forced, *state.upheld] if state else []
    blocking = [fid for fid in upheld if state and state.blocks(fid)]
    notes = [fid for fid in upheld if fid not in blocking]
    if state:
        notes.extend(state.open_notes())
    disputed = [fid for fid in (state.disputed if state else {}) if fid != review_judge.APPROVAL and fid not in notes]
    verdict = {
        "outcome": kind,
        "upheld": [state.findings[f].model_dump() for f in upheld] if state else [],
        "unresolved": [state.findings[f].model_dump() for f in disputed] if state else [],
        "notes": [state.findings[f].model_dump() for f in notes] if state else [],
        "dropped": list(state.dropped) if state else [],
    }
    hold: str | None = None
    generation = row.generation
    if kind == "pass":
        row.state = "pass"
        body = (
            f"The review of candidate {generation} passed. Deliver as the "
            'goal asks (task_assign with purpose "delivery"), then claim done with goal_note kind "done_claim".'
        )
    elif kind == "findings":
        failed = await review_flow.failures(s, cycle) + 1  # read before this review is one of them
        row.state = "findings"
        lines = "\n".join(_finding_lines(state, blocking)) if state else ""
        commits = row.request.get("commits") or []  # as the lead named them, checked by review_flow.commits_of
        if failed >= 2:
            hold = "two_failed_reviews"
        body = (
            f"The review of candidate {generation} upheld {len(blocking)} finding(s), quality review {failed} of 2:\n"
            f"{lines}\n"
            + (
                "Assign tasks that fix them, then call ready_for_review again."
                + (
                    f"\nThe commits of this review: {json.dumps(commits)}\nCorrect any invalid range and "
                    "update the heads of changed work before you call ready_for_review again."
                    if commits
                    else ""
                )
                if hold is None
                else "That was the second failed review: the goal waits for the owner. Do not claim done."
            )
        )
    else:
        if kind == "unresolved":
            row.state, hold = "unresolved", "unresolved"
        else:
            row.state, hold = "failed", detail.code
            verdict["why"] = lead_text(str(detail), 2000)
            if detail.required_total:
                verdict.update(
                    required_total=detail.required_total, original_total=goal.total_budget, session=session.n
                )
        body = (
            f"The review of candidate {generation} stopped: {HOLD_WORDS[hold]}. The goal waits for the owner. Do not "
            "claim done." + (f"\nWhy: {verdict['why']}" if verdict.get("why") else "")
        )
    if disputed and state and reader(row) == READER:
        claimed = [
            line + (" (a fix the reviewer claims and the critic disputes)" if fid in state.fixed else "")
            for fid in disputed
            for line in _finding_lines(state, [fid])
        ]
        body += "\nStill disputed when the review ended, so not settled and not taken as fixed:\n" + "\n".join(claimed)
    if notes and state:
        body += "\nNotes (non-blocking):\n" + "\n".join(_finding_lines(state, notes))
    first = body.split("\n", 1)[0]
    if reader(row) == READER:
        body += f"\n{NOTHING_RAN}"
        first = f"{first[: 499 - len(NOTHING_RAN)]} {NOTHING_RAN}"  # the journal line the owner reads says it too
    row.verdict, row.decided_at, row.updated_at = verdict, now, now
    cycle.version += 1
    cycle.updated_at = now
    if hold is not None:
        _hold(goal, cycle, hold, now)
        await tell_hold(s, settings, goal, cycle)
    store.add_journal_row(
        s,
        goal.id,
        "state",
        first[:500],
        actor="chain",
        session_n=session.n,
        evidence=[f"review:{row.id}"],
    )
    return await _wake(s, settings, last_run, f"Review of candidate {generation}: {kind}", body, row.id)


async def _wake(
    s: AsyncSession, settings: Any, run_id: uuid.UUID | None, title: str, body: str, review_id: uuid.UUID
) -> continuation.ResultRecorded | None:
    """The lead's one result in the harness's words, written into the pending intention of a role's run (before the
    first, the review's own) while its session is open; otherwise that intention is closed quietly (the lead reads the
    outcome at its next session). Once: a second write of the same source is a no-op (the inbox key)."""
    # Before the first role run: the review's own intention (``watch``), made at the freeze.
    kind, source = (intentions.SOURCE_SUBTASK, run_id) if run_id is not None else (intentions.SOURCE_REVIEW, review_id)
    intention = await s.scalar(
        select(Intention).where(
            Intention.agent_id == settings.agent_id,
            Intention.source_kind == kind,
            Intention.source_id == str(source),
        )
    )
    if intention is None or intention.state != continuation.STATE_PENDING:
        return None
    open_session = await s.scalar(
        select(GoalSession.id).where(
            GoalSession.agent_id == settings.agent_id,
            GoalSession.root_id == intention.root_id,
            GoalSession.ended_at.is_(None),
        )
    )
    if intention.wake_policy != intentions.WAKE_CONTINUE or open_session is None:
        await _close_quietly(s, settings, run_id) if run_id is not None else await _unwatch(s, settings, review_id)
        return None
    return await continuation.record_result(
        s,
        settings.agent_id,
        intention_id=intention.id,
        source_kind=kind,
        source_id=source,
        msg_type="INFORM",
        title=title,
        body=body,
        correlation_id=str(review_id),
        settings=settings,
    )


async def tell_hold(s: AsyncSession, settings: Any, goal: Goal, cycle: GoalReviewCycle) -> None:
    """The owner's one notice of a held cycle (keyed by its ``notice_key``), in the caller's transaction, in the
    harness's fixed words: never the reviewer's text. ``notice_sent`` once it is written, or was already."""
    if cycle.state != "held" or cycle.notice_sent or cycle.notice_key is None:
        return
    from nous.goals.review_service import restart_refusal, restart_used  # it imports this module's neighbours only

    ref = owner_message.label(goal)
    why = HOLD_WORDS.get(str(cycle.hold_reason), "its review stopped")
    if goal.daily_at_minute is not None:
        then = "it runs again on its next day; you can pause or finish it on the Goals screen"
    elif restart_refusal(goal, cycle, await restart_used(s, cycle)) is None:
        then = (
            "open this goal on the Goals screen and choose Restart fixing. "
            "A reply cannot restart a review"
        )
        if goal.state == "paused" and goal.pause_reason != "waiting_for_owner":
            then += ". The goal will stay paused until you resume it"
    else:  # the one restart of a quality hold is used
        then = "on the Goals screen, confirm it done or cancel it"
    written = await owner_message.tell_owner(
        s,
        goal.agent_id,
        settings,
        goal=goal,
        source_id=cycle.notice_key,
        title=f"Goal {ref} is held after its review",
        body=f"Goal {ref} {owner_message.quoted_title(goal)} is held: {why}. Next, {then}.",
    )
    # False is also "written already" (a retry): then the row is there. None of these: no channel, try next tick.
    if written or continuation.owner_channel(settings, goal.origin_channel) is not None:
        cycle.notice_sent = True


async def send_notices(db: Any, settings: Any) -> int:
    """The driver's: each held cycle whose notice was not written, and each day closed whose day notice was not
    (no channel then, or a crash), is told again, under the goal's lock and the cycle's. What was chosen is read
    again under them: a cycle the owner acted on meanwhile (restarted, its day confirmed) or told already is left.
    One item that fails is logged and left for the next tick: never the notices after it, nor the day's close.
    Returns how many were written."""
    async with db.session() as s:
        pending = (
            await s.execute(
                select(GoalReviewCycle.goal_id, GoalReviewCycle.n)
                .where(
                    GoalReviewCycle.agent_id == settings.agent_id,
                    GoalReviewCycle.notice_sent.is_(False),
                    or_(
                        GoalReviewCycle.state == "held",
                        # every closed day: ``close_day``. shortcut: a goal with no channel is retried every tick
                        # with no bound (one cheap read each); bound it if such goals pile up.
                        and_(GoalReviewCycle.state == "closed", GoalReviewCycle.sched_date.is_not(None)),
                    ),
                )
                .order_by(GoalReviewCycle.goal_id, GoalReviewCycle.n)
            )
        ).all()
    sent = 0
    for goal_id, n in pending:
        try:
            sent += await _send_notice(db, settings, goal_id, n)
        except Exception:
            logger.exception(
                "review: the notice of goal %s cycle %s was not sent; it is tried again next tick", goal_id, n
            )
    return sent


async def _send_notice(db: Any, settings: Any, goal_id: uuid.UUID, n: int) -> int:
    """``send_notices``'s one item, in its own transaction: 1 when its notice is written now."""
    async with db.session() as s:
        goal = await s.scalar(
            select(Goal).where(Goal.id == goal_id, Goal.agent_id == settings.agent_id).with_for_update()
        )
        cycle = await s.scalar(
            select(GoalReviewCycle)
            .where(
                GoalReviewCycle.agent_id == settings.agent_id,
                GoalReviewCycle.goal_id == goal_id,
                GoalReviewCycle.n == n,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if goal is None or cycle is None or cycle.notice_sent:
            return 0
        if cycle.state == "held":
            await tell_hold(s, settings, goal, cycle)
        elif cycle.state == "closed" and cycle.sched_date is not None:
            line = await s.scalar(
                select(GoalJournal.text)
                .where(
                    GoalJournal.agent_id == goal.agent_id,
                    GoalJournal.goal_id == goal.id,
                    GoalJournal.evidence.contains([f"{DAY_REF}{cycle.n}"]),
                )
                .order_by(GoalJournal.seq.desc())
                .limit(1)
            )
            await tell_day(s, settings, goal, cycle, line or f"Day {cycle.sched_date:%Y-%m-%d} was not confirmed.")
        else:  # restarted (superseded), its day confirmed (cleared) meanwhile: nothing to tell any more
            return 0
        told = int(bool(cycle.notice_sent))
        await s.commit()
        return told


DAY_WORDS = {  # an open cycle at its day's end, by its latest review (``review_service.phase_of``)
    "building": "the work was not declared ready for its review, or its fixes were not",
    "ready": "its review did not finish",
    "reviewing": "its review did not finish",
    "findings": "the review's findings were not fixed",
    "passed": "the review passed, but the day was not confirmed",
}
DAY_REF = "review-day:"  # the journal line of a day's end: the evidence of its cycle number


def day_key(goal: Goal, n: int) -> uuid.UUID:
    """The owner notice of the end of cycle ``n``'s day: one per goal and cycle."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"nous:review-day:{goal.agent_id}:{goal.id}:{n}")


async def tell_day(s: AsyncSession, settings: Any, goal: Goal, cycle: GoalReviewCycle, line: str) -> None:
    """The owner's one notice of a day that ended unconfirmed (``line``: its journal line), keyed by goal and cycle,
    in the caller's transaction. ``notice_sent`` once it is written, or was already; else ``send_notices`` retries."""
    if cycle.notice_sent:
        return
    ref, day = owner_message.label(goal), f"{cycle.sched_date:%Y-%m-%d}"
    written = await owner_message.tell_owner(
        s,
        goal.agent_id,
        settings,
        goal=goal,
        source_id=day_key(goal, cycle.n),
        title=f"Goal {ref}: day {day} was not confirmed",
        body=f"Goal {ref} {owner_message.quoted_title(goal)}: {line} The next day runs as scheduled.",
    )
    if written or continuation.owner_channel(settings, goal.origin_channel) is not None:
        cycle.notice_sent = True


async def close_day(
    s: AsyncSession, settings: Any, store: Any, goal: Goal, cycle: GoalReviewCycle, now: datetime
) -> bool:
    """The one end of a day of a goal that runs every day while its cycle is open or held (the driver's sweep, the
    store's close of an unconfirmed day and the next day's cycle all end it here), under the goal's lock and the
    cycle's: the cycle is closed and not current, with one journal line and one owner notice in the harness's
    words (none for a held day whose hold notice was sent: one message a day; a notice not written is retried by
    ``send_notices``). False, and nothing done, for a cycle of no day or one already ended."""
    from nous.goals.review_service import phase_of  # it imports this module's neighbours only; kept local

    if cycle.sched_date is None or cycle.state not in ("open", "held"):
        return False
    told = cycle.state == "held" and cycle.notice_sent  # the owner has the hold's notice: one message a day
    if cycle.state == "held":
        why = HOLD_WORDS.get(str(cycle.hold_reason), "its review stopped")
    else:
        why = DAY_WORDS[phase_of(cycle, await review_flow.latest_review(s, cycle))]
    cycle.state, cycle.current = "closed", False
    cycle.version += 1
    cycle.updated_at = now
    await review_flow.stale_live(s, cycle)
    line = f"Day {cycle.sched_date:%Y-%m-%d} was not confirmed: {why}."
    store.add_journal_row(s, goal.id, "state", line, actor="harness", evidence=[f"{DAY_REF}{cycle.n}"])
    if not told:
        cycle.notice_key, cycle.notice_sent = day_key(goal, cycle.n), False
        await tell_day(s, settings, goal, cycle, line)
    return True


async def close_past_days(db: Any, settings: Any, store: Any) -> int:
    """The driver's, each tick: the open or held cycle of a day before today of a goal that runs every day (whose
    day's session has ended) is ended (``close_day``). The next day runs as scheduled; no pause is cleared, and
    yesterday's PASS is no PASS today. Returns the days closed."""
    async with db.session() as s:
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        today = pacing.session_day(settings, now)
        past = (
            await s.execute(
                select(GoalReviewCycle.goal_id, GoalReviewCycle.n).where(
                    GoalReviewCycle.agent_id == settings.agent_id,
                    GoalReviewCycle.current.is_(True),
                    GoalReviewCycle.sched_date < today,
                    GoalReviewCycle.state.in_(("open", "held")),
                )
            )
        ).all()
    closed = 0
    for goal_id, n in past:
        async with db.session() as s:
            open_day = await s.scalar(  # the order every writer takes: the open session, the goal, the cycle
                select(review_flow.session_day(settings))
                .where(
                    GoalSession.agent_id == settings.agent_id,
                    GoalSession.goal_id == goal_id,
                    GoalSession.ended_at.is_(None),
                )
                .with_for_update()
            )
            goal = await s.scalar(
                select(Goal).where(Goal.id == goal_id, Goal.agent_id == settings.agent_id).with_for_update()
            )
            cycle = await review_flow.current_cycle(s, settings.agent_id, goal_id)
            if (
                goal is None
                or cycle is None
                or cycle.n != n
                or open_day == cycle.sched_date  # its day's session still runs: it closes first
            ):
                continue
            now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
            if await close_day(s, settings, store, goal, cycle, now):
                await s.commit()
                closed += 1
    return closed


def _hold(goal: Goal, cycle: GoalReviewCycle, reason: str, now: datetime) -> None:
    """The cycle held for ``reason`` with one owner notice staged; a one-off goal that is active with no owner
    request is paused for the owner (an owner's own pause or request is kept; a daily goal is never paused)."""
    if cycle.state != "open":
        return
    cycle.state, cycle.hold_reason = "held", reason
    cycle.notice_key, cycle.notice_sent = uuid.uuid4(), False
    if goal.daily_at_minute is None and goal.state == "active" and goal.pending_request is None:
        goal.state, goal.pause_reason, goal.next_wake_at, goal.updated_at = "paused", "waiting_for_owner", None, now
