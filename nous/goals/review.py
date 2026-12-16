"""The team-goal review quality gate: built, inactive (PR B; codex-tasks/TEAM-REVIEW-SPEC-FINAL-2026-12-15.md).

Pure helpers the gate will use once ``REVIEW_ACTIVE`` is on (PR D): the report text as frozen, the candidate digest,
the review model, the frozen cases and the verdict validator with its strict JSON decoding. Nothing here is called by a
live goal: ``task_assign`` refuses a ``review`` argument while the gate is inactive (``team_tools.task_assign``).

Left to PR D (the schema needs nothing more): check a claim's journal row against its agent, goal, kind and body at
binding and at finish; check a send's attempt evidence (a ledger entry or Telegram attempt that succeeded, never an
outcome value alone); give a review only a task of purpose ``review`` and of its own cycle at binding; refuse a review
model while worker options are off (``worker_options.model_problem`` then checks nothing); run
``backfill_session_days`` once before activation.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text

from nous import worker_options
from nous.goals import pacing
from nous.goals.quote import _visible
from nous.goals.store import JOURNAL_MAX_CHARS
from nous.storage.database import Database

REVIEW_ACTIVE = False  # PR D turns the gate on
# The nous_system.config key of an agent's activation marker (the table's key is its only key): written by PR D only.
ACTIVATION_KEY_PREFIX = "goal_review_activated_at:"

# The review model: ``auto`` picks by the size of the candidate. Thresholds are initial constants (owner, spec v4).
REVIEW_MODEL_AUTO = "auto"
SMALL_MODEL = "claude-sonnet-5-5"
LARGE_MODEL = "claude-opus-5-5"
LARGE_REQUIREMENTS = 8
LARGE_FILES = 15  # kept files, ZIP entries included
LARGE_LINES = 3000
CODE_REQUIREMENTS = 5  # with code in the candidate
CODE_LINES = 1500
CODE_SUFFIXES = frozenset(
    ".py .pyi .ipynb .js .mjs .cjs .ts .tsx .jsx .go .rs .java .kt .c .h .cc .cpp .hpp .cs .rb .php .swift .scala "
    ".sh .bash .ps1 .sql .r .lua .pl .svelte .vue".split()
)

MAX_CASES = 12
# The reviewer prints this one line from the interpreter it tests; a version anywhere else in the output proves nothing.
RUNTIME_PROBE = "import sys; print('NOUS_RUNTIME=%d.%d' % sys.version_info[:2])"
_MARKER = re.compile(r"^NOUS_RUNTIME=(\d+)\.(\d+)[ \t\r]*$", re.MULTILINE)
_VERSION = re.compile(r"^(?:python|py|cpython)?\s*v?(\d+)\.(\d+)$", re.IGNORECASE)
# "Python 3.11", "python3.11/3.13", "Python 3.11, 3.12 and 3.13": every version of a list that follows the name
_V = r"3\.\d{1,2}(?!\d|\.\d)"
_TEXT_VERSIONS = re.compile(rf"\b(?:python|py|cpython)\s*v?{_V}(?:\s*(?:/|,|and|or|,\s*and)\s*v?{_V})*", re.IGNORECASE)
_TEXT_LIMIT = re.compile(r"(?<![\w.])([A-Za-z_]\w*)\s*(>=|<=|==|<|>)\s*(\d+)(?!\d|\.\d)")
_REF = re.compile(r"obs-([A-Za-z0-9_-]{1,64})")  # used with fullmatch: no trailing newline


class ReviewRefused(Exception):
    """A review the harness will not freeze; the text says why."""


# ---- the candidate -----------------------------------------------------------------------------------------------


def report_body(text: str) -> str:
    """The report text as ``goal_note`` stores it (``_plain(text).strip()``), refused when empty or when the journal
    would clip it: an overlong report is made a file deliverable instead."""
    body = _visible(text).strip()
    if not body:
        raise ReviewRefused("the report text is empty")
    if len(body) > JOURNAL_MAX_CHARS:
        raise ReviewRefused(
            f"the report text has {len(body)} characters, more than the {JOURNAL_MAX_CHARS} a note keeps: "
            "keep it as a file and review the file"
        )
    return body


def candidate_digest(items: Iterable[Mapping[str, Any]], choices: Any, cases: Any, criteria_rev: str | None) -> str:
    """SHA-256 of the candidate: each item's role, name and sha256 in a stable order, the choices, the cases and the
    criteria revision. Where an item came from (its producer, its path) is left out, so a byte-identical copy is the
    same candidate."""
    body = {
        "items": sorted([item["role"], item["name"], item["sha256"]] for item in items),
        "choices": choices,
        "cases": cases,
        "criteria_rev": criteria_rev,
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_code(name: str) -> bool:
    return PurePosixPath(name.replace("\\", "/")).suffix.lower() in CODE_SUFFIXES


def review_model(settings: Any, *, requirements: int, names: Sequence[str], lines: int) -> tuple[str, str]:
    """The model for a review and why. ``names`` are the candidate's files, each ZIP entry included, so code is
    counted from what the candidate holds, never from what the sandbox allows. Refused when the owner's model list
    does not have it."""
    hits = [
        why
        for why, hit in (
            (f"{requirements} requirements", requirements >= LARGE_REQUIREMENTS),
            (f"{len(names)} files", len(names) >= LARGE_FILES),
            (f"{lines} text lines", lines >= LARGE_LINES),
            (
                f"code with {requirements} requirements and {lines} lines",
                any(is_code(name) for name in names) and (requirements >= CODE_REQUIREMENTS or lines >= CODE_LINES),
            ),
        )
        if hit
    ]
    model = LARGE_MODEL if hits else SMALL_MODEL
    problem = worker_options.model_problem(settings, model)
    if problem is not None:
        raise ReviewRefused(problem)
    return model, ("large: " + ", ".join(hits)) if hits else "small: a short candidate"


# ---- the cases ---------------------------------------------------------------------------------------------------


def _version(text: str) -> tuple[int, int]:
    match = _VERSION.match(text.strip())
    if match is None:
        raise ReviewRefused(f"runtime {text[:40]!r} is not a major.minor version such as 3.12")
    return int(match[1]), int(match[2])


def build_cases(
    runtimes: Sequence[str], limits: Sequence[str], done_text: str, requirements: Sequence[str]
) -> list[dict[str, str]]:
    """The review's cases, in a stable order: each runtime the lead named or the done text names (Python x.y), each
    limit the lead named or the done text states (``name >= n``), each once, then one per numbered requirement.
    Refused, never cut, above ``MAX_CASES``."""
    versions = {_version(r) for r in runtimes}
    for listed in _TEXT_VERSIONS.finditer(done_text):
        versions |= {(int(a), int(b)) for a, b in re.findall(r"(3)\.(\d{1,2})", listed[0])}
    stated = {"".join(limit.split()) for limit in limits if limit.strip()}
    stated |= {f"{m[1]}{m[2]}{m[3]}" for m in _TEXT_LIMIT.finditer(done_text)}
    cases = [{"case_id": f"runtime-{a}.{b}", "kind": "runtime", "value": f"{a}.{b}"} for a, b in sorted(versions)]
    cases += [{"case_id": f"limit-{i}", "kind": "limit", "value": v} for i, v in enumerate(sorted(stated), 1)]
    cases += [{"case_id": f"req-{i}", "kind": "requirement", "value": r} for i, r in enumerate(requirements, 1)]
    if len(cases) > MAX_CASES:
        raise ReviewRefused(
            f"the review would need {len(cases)} cases, at most {MAX_CASES}: split it into reviews of fewer "
            "requirements or runtimes"
        )
    return cases


# ---- strict decoding -------------------------------------------------------------------------------------------


class DuplicateKeyError(json.JSONDecodeError):
    """A JSON object names a key twice. A ``JSONDecodeError``, so the malformed-input handlers take it; the message is
    constant because they log ``e.msg`` and a key may be anything."""

    def __init__(self) -> None:
        super().__init__("duplicate key", "", 0)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise DuplicateKeyError()
    return dict(pairs)


def strict_loads(text: str) -> Any:
    """``json.loads`` that refuses a key named twice in one object."""
    return json.loads(text, object_pairs_hook=_unique_pairs)


# ---- the verdict -----------------------------------------------------------------------------------------------


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_id: str = Field(min_length=1, max_length=40)
    case_id: str = Field(min_length=1, max_length=80)
    expected: str = Field(default="", max_length=2000)
    observed: str = Field(default="", max_length=2000)
    result: Literal["pass", "fail", "not_run"]
    ref: str | None = Field(default=None, max_length=68)
    source: str | None = Field(default=None, max_length=255)
    quote: str | None = Field(default=None, max_length=2000)
    reason: str = Field(default="", max_length=2000)


class Disposition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finding: str = Field(min_length=1, max_length=40)
    status: Literal["fixed", "open"]
    check_id: str | None = Field(default=None, max_length=40)


class Verdict(BaseModel):
    """The typed payload of a review run's ``submit_final_report``."""

    model_config = ConfigDict(extra="forbid")

    candidate_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    verdict: Literal["pass", "findings"]
    checks: list[Check] = Field(max_length=60)
    dispositions: list[Disposition] = Field(default_factory=list, max_length=60)
    findings: list[str] = Field(default_factory=list, max_length=30)


@dataclass(frozen=True)
class Observation:
    """One ``brain.goal_review_observations`` row."""

    review_id: uuid.UUID
    run_id: uuid.UUID
    try_: int
    call_id: str
    exit_code: int | None
    ended: str | None
    stdout_head: str

    @property
    def ok(self) -> bool:
        """The box run succeeded: it exited 0 and the box did not end it (``box/protocol.py`` RunResult)."""
        return self.exit_code == 0 and self.ended is None


@dataclass(frozen=True)
class Outcome:
    state: Literal["pass", "findings", "invalid"]
    checks: tuple[dict[str, Any], ...] = ()
    reasons: tuple[str, ...] = ()


def runtime_marker(stdout: str) -> str | None:
    """The one ``major.minor`` the output's marker lines name, or None for none or for two different ones."""
    found = {f"{int(a)}.{int(b)}" for a, b in _MARKER.findall(stdout)}
    return found.pop() if len(found) == 1 else None


def _invalid(why: str) -> Outcome:
    return Outcome("invalid", reasons=(why,))


def validate_verdict(
    raw: str | Mapping[str, Any],
    *,
    review_id: uuid.UUID,
    run_id: uuid.UUID,
    try_: int,
    digest: str,
    cases: Sequence[Mapping[str, str]],
    observations: Iterable[Observation],
    sources: Mapping[str, str],
    code: bool,
    prior: Sequence[str] = (),
) -> Outcome:
    """The harness's reading of a review's verdict: ``invalid`` when it does not parse, does not fit its schema, names
    another candidate than the frozen ``digest``, passes with findings, disposes of a finding ``prior`` does not
    hold, or cites evidence that is not there or does not show what it claims; ``findings`` when a check failed or did
    not run, a case or the code run is missing, or an earlier finding (``prior``, by id) is not shown fixed; ``pass``
    only otherwise and only when the reviewer said pass. ``raw`` as text is decoded
    strictly (a key twice is invalid)."""
    try:
        verdict = Verdict.model_validate(strict_loads(raw) if isinstance(raw, str) else raw)
    except json.JSONDecodeError:
        return _invalid("the verdict is not valid JSON")
    except ValidationError:
        return _invalid("the verdict does not fit its schema")
    if verdict.candidate_digest != digest:
        return _invalid("the verdict is about another candidate")
    if verdict.verdict == "pass" and verdict.findings:
        return _invalid("the verdict passes and lists findings")
    if unknown := {d.finding for d in verdict.dispositions} - set(prior):
        return _invalid(f"the verdict disposes of {len(unknown)} finding(s) this review was not given")
    by_case = {case["case_id"]: case for case in cases}
    seen = {(o.review_id, o.run_id, o.try_, o.call_id): o for o in observations}
    check_ids: set[str] = set()
    refs: set[str] = set()  # the call ids already cited
    checks: list[dict[str, Any]] = []
    for check in verdict.checks:
        if check.check_id in check_ids:
            return _invalid(f"check {check.check_id} is listed twice")
        check_ids.add(check.check_id)
        case = by_case.get(check.case_id)
        if case is None:
            return _invalid(f"check {check.check_id} names no case of this review")
        quoted = check.source is not None or check.quote is not None
        if check.result == "not_run":
            if not check.reason.strip() or check.ref is not None or quoted:
                return _invalid(f"check {check.check_id} did not run: it needs a reason and no evidence")
        elif check.ref is not None:
            if quoted:
                return _invalid(f"check {check.check_id} cites a run and a quote")
            match = _REF.fullmatch(check.ref)
            obs = None if match is None else seen.get((review_id, run_id, try_, match[1]))
            if obs is None:
                return _invalid(f"check {check.check_id} cites {check.ref!r}, no run of this review try")
            if obs.call_id in refs:
                return _invalid(f"run {check.ref!r} is cited by two checks")
            refs.add(obs.call_id)
            if check.result == "pass" and not obs.ok:
                return _invalid(f"check {check.check_id} passes on {check.ref}, a run that did not succeed")
            if (
                check.result == "pass"
                and case["kind"] == "runtime"
                and runtime_marker(obs.stdout_head) != case["value"]
            ):
                return _invalid(
                    f"check {check.check_id} passes on {check.ref}, which does not show Python {case['value']}"
                )
        elif quoted:
            if code or case["kind"] == "runtime":
                return _invalid(f"check {check.check_id} needs a run, not a quote")
            text = sources.get(check.source or "")
            if text is None or not (check.quote or "").strip() or (check.quote or "") not in text:
                return _invalid(f"check {check.check_id} quotes what its source does not say")
        else:
            return _invalid(f"check {check.check_id} has no evidence")
        checks.append(check.model_dump(exclude_none=True))
    covered = {check["case_id"] for check in checks}
    checks += [
        {"check_id": f"derived-{c}", "case_id": c, "result": "not_run", "reason": "not covered"}
        for c in by_case
        if c not in covered
    ]
    if code and not any("ref" in check for check in checks):
        checks.append(
            {"check_id": "derived-run", "case_id": "", "result": "not_run", "reason": "no run in the sandbox"}
        )
    passed = {check["check_id"] for check in checks if check["result"] == "pass"}
    still_open = {d.finding for d in verdict.dispositions if d.status == "open"}
    done = {d.finding for d in verdict.dispositions if d.status == "fixed" and d.check_id in passed} - still_open
    reasons = [f"earlier finding {f} is not shown fixed" for f in prior if f not in done]
    reasons += [f"{check['check_id']}: {check['result']}" for check in checks if check["result"] != "pass"]
    if verdict.verdict == "findings":
        reasons.append("the reviewer found problems")
    return Outcome("findings" if reasons else "pass", tuple(checks), tuple(reasons))


# ---- the session day -------------------------------------------------------------------------------------------


async def backfill_session_days(db: Database, settings: Any, agent_id: str, *, before: datetime) -> int:
    """Store the scheduling day of each session that started before ``before`` (when migration 150 was applied: the
    driver stores the day of every later daily session when it starts) of a goal that runs every day, and return how
    many were filled. Not wired: PR D runs it once per agent before activation, behind a per-agent marker. The pacing
    zone and whether a goal runs every day are read from the settings and goals as they are NOW, an approximation for
    sessions started under another zone or schedule. Only NULL days are written."""
    tz = pacing.zone(settings)
    async with db.session() as s:
        result = await s.execute(
            text(
                "UPDATE brain.goal_sessions AS s SET sched_date = (s.started_at AT TIME ZONE :zone)::date "
                "FROM brain.goals AS g WHERE g.id = s.goal_id AND g.agent_id = s.agent_id "
                "AND g.daily_at_minute IS NOT NULL AND s.sched_date IS NULL AND s.agent_id = :agent "
                "AND s.started_at < :before"
            ),
            {"zone": "UTC" if tz is None else tz.key, "agent": agent_id, "before": before},
        )
        await s.commit()
    return result.rowcount
