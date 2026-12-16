"""The adversarial review's rules, with no database: the envelope each role turn ends with, its check against the turns
before it and the frozen work, and what comes next.

One review is at most ``EXCHANGES`` exchanges of a reviewer turn (R) and a critic turn (C), in this order: R1, C1, R2,
C2, R3, C3. R1 lists the findings, each citing ``file:line`` with the quoted text; a later R adds none, except in answer
to a disputed approval. C gives one
verdict per finding R put to it: AGREE upholds it, OUT_OF_SCOPE drops it, DISAGREE_EVIDENCE (with its own citation) and
DISAGREE_CONCERN (a reason, no citation) send it back to R, who maintains it with a citation or withdraws it. A
withdrawal after a mere concern needs a citation too: R may not give up a finding only because it was called
speculative. When R approves (it holds no finding), C gives a verdict on the approval itself.

After a C turn: nothing left to argue and some finding upheld is FINDINGS; nothing upheld, nothing left and the
approval agreed is PASS; anything left after C3 is UNRESOLVED, unless some finding was upheld, which is FINDINGS. An
approval C does not agree with goes back to R at the next exchange, who either approves again with a citation that
grounds it, or withdraws the approval and raises the findings it now sees (each cited, C judges them as R1's). A PASS
needs C's AGREE by C3: an approval still disputed after C3 is UNRESOLVED.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nous.goals.review import strict_loads

EXCHANGES = 3
MARKER = "REVIEW_ENVELOPE"
APPROVAL = "approval"
FINDINGS_MAX = 20
_ID = r"^F[1-9][0-9]?$"
_FENCE = re.compile(r"^\s*```(?:json)?\s*\n(.*)\n\s*```\s*$", re.DOTALL)


class Malformed(ValueError):
    """A role turn whose envelope is missing, not well formed, or not true to the turns before it or the frozen work."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Citation(_Strict):
    file: str = Field(min_length=1, max_length=400)
    line: int = Field(ge=1)
    quote: str = Field(min_length=1, max_length=2000)


class Finding(Citation):
    id: str = Field(pattern=_ID)
    severity: Literal["P1", "P2", "P3"]
    claim: str = Field(min_length=1, max_length=2000)


class Response(_Strict):
    id: str = Field(min_length=1, max_length=10)
    action: Literal["maintain", "withdraw"]
    why: str = Field(min_length=1, max_length=2000)
    cite: Citation | None = None


class ReviewerTurn(_Strict):
    role: Literal["reviewer"]
    exchange: int = Field(ge=1, le=EXCHANGES)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    verdict: Literal["approve", "findings"]
    findings: list[Finding] = Field(default_factory=list, max_length=FINDINGS_MAX)
    responses: list[Response] = Field(default_factory=list, max_length=FINDINGS_MAX + 1)


class CriticVerdict(_Strict):
    id: str = Field(min_length=1, max_length=10)
    verdict: Literal["AGREE", "DISAGREE_EVIDENCE", "DISAGREE_CONCERN", "OUT_OF_SCOPE"]
    why: str = Field(default="", max_length=2000)
    cite: Citation | None = None


class CriticTurn(_Strict):
    role: Literal["critic"]
    exchange: int = Field(ge=1, le=EXCHANGES)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    verdicts: list[CriticVerdict] = Field(max_length=FINDINGS_MAX + 1)


Turn = ReviewerTurn | CriticTurn


def envelope_spec(role: str, exchange: int, digest: str) -> str:
    """What the task text tells a role its report must end with."""
    if role == "reviewer":
        body = (
            f'{{"role": "reviewer", "exchange": {exchange}, "digest": "{digest}", "verdict": "approve" or "findings", '
            '"findings": [{"id": "F1", "severity": "P1", "file": "<path as listed>", "line": 12, "quote": "<the exact '
            'text of that line or lines>", "claim": "<what is wrong>"}], "responses": [{"id": "F1", "action": '
            '"maintain" or "withdraw", "why": "<reason>", "cite": {"file": "...", "line": 3, "quote": "..."}}]}'
        )
    else:
        body = (
            f'{{"role": "critic", "exchange": {exchange}, "digest": "{digest}", "verdicts": [{{"id": "F1" or '
            '"approval", "verdict": "AGREE" or "DISAGREE_EVIDENCE" or "DISAGREE_CONCERN" or "OUT_OF_SCOPE", "why": '
            '"<reason>", "cite": {"file": "...", "line": 3, "quote": "..."}}]}'
        )
    return (
        f"End your final report with a line that says only {MARKER}, followed by one JSON object, and nothing after "
        f"it:\n{body}"
    )


def parse(text: str | None, *, role: str, exchange: int, digest: str) -> Turn:
    """The envelope at the end of a role's report. Raises Malformed."""
    if not text or MARKER not in text:
        raise Malformed(f"the report has no {MARKER} block")
    tail = text.rsplit(MARKER, 1)[1].strip()
    fenced = _FENCE.match(tail)
    if fenced:
        tail = fenced[1]
    try:
        raw = strict_loads(tail)
        turn: Turn = (ReviewerTurn if role == "reviewer" else CriticTurn).model_validate(raw)
    except (ValueError, ValidationError) as e:
        raise Malformed(f"the {MARKER} block is not a valid {role} envelope ({type(e).__name__})") from None
    if turn.exchange != exchange:
        raise Malformed(f"the envelope says exchange {turn.exchange}, this is exchange {exchange}")
    if turn.digest != digest:
        raise Malformed("the envelope names another candidate")
    return turn


def _norm(text: str) -> str:
    return " ".join(text.split())


def cite_problem(cite: Citation, frozen: Mapping[str, Sequence[str]]) -> str | None:
    """Why ``cite`` is not true to the frozen work, or None: the file is one of it, the line is in it, and the quote is
    the text found from that line on (spaces aside)."""
    lines = frozen.get(cite.file)
    if lines is None:
        return f"{cite.file[:120]!r} is not a file of the work under review"
    if cite.line > len(lines):
        return f"{cite.file[:120]} has {len(lines)} lines, not {cite.line}"
    wanted = _norm(cite.quote)
    span = max(1, len([part for part in cite.quote.splitlines() if part.strip()]))
    found = _norm(" ".join(lines[cite.line - 1 : cite.line - 1 + span]))
    if not wanted or wanted not in found:
        return f"the quote is not what {cite.file[:120]} says at line {cite.line}"
    return None


@dataclass
class State:
    """What the turns so far settled. ``open``: the findings C is to judge next, or R is to answer next."""

    findings: dict[str, Finding] = field(default_factory=dict)
    upheld: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)  # withdrawn by R, or out of scope by C
    disputed: dict[str, CriticVerdict] = field(default_factory=dict)  # C's verdict R is to answer
    to_audit: list[str] = field(default_factory=list)  # what C is to judge next, ``APPROVAL`` among them
    approved_by_r: bool = False
    approval_withdrawn: bool = False
    approval_agreed: bool = False


def _need_cite(cite: Citation | None, frozen: Mapping[str, Sequence[str]], what: str) -> None:
    if cite is None:
        raise Malformed(f"{what} needs a citation")
    if (problem := cite_problem(cite, frozen)) is not None:
        raise Malformed(f"{what}: {problem}")


def apply(state: State, turn: Turn, frozen: Mapping[str, Sequence[str]]) -> None:
    """Check ``turn`` against the turns before it (``state``) and the frozen work, then add it to ``state``. Raises
    Malformed, and then changes nothing."""
    if isinstance(turn, ReviewerTurn):
        _reviewer(state, turn, frozen)
    else:
        _critic(state, turn, frozen)


def _reviewer(state: State, turn: ReviewerTurn, frozen: Mapping[str, Sequence[str]]) -> None:
    if turn.exchange == 1:
        if turn.responses:
            raise Malformed("the first review answers nothing")
        ids = [f.id for f in turn.findings]
        if len(set(ids)) != len(ids):
            raise Malformed("a finding id is used twice")
        if (turn.verdict == "approve") != (not turn.findings):
            raise Malformed("approve means no findings, and findings means at least one")
        for f in turn.findings:
            _need_cite(f, frozen, f"finding {f.id}")
        state.findings = {f.id: f for f in turn.findings}
        state.to_audit = [*ids] if ids else [APPROVAL]
        state.approved_by_r = turn.verdict == "approve"
        return
    raised = [f.id for f in turn.findings]
    if raised:  # only in answer to a disputed approval, which had no findings to argue
        if APPROVAL not in state.disputed:
            raise Malformed("a later review may add findings only after the critic disputed its approval")
        if len(set(raised)) != len(raised) or set(raised) & set(state.findings):
            raise Malformed("a finding id is used twice")
        for f in turn.findings:
            _need_cite(f, frozen, f"finding {f.id}")
    owed = list(state.disputed)
    got = [r.id for r in turn.responses]
    if sorted(got) != sorted(owed):
        raise Malformed(f"the review must answer exactly {', '.join(owed) or 'nothing'}")
    maintained: list[str] = []
    withdrawn_approval = False
    for r in turn.responses:
        verdict = state.disputed[r.id]
        if r.id == APPROVAL:
            if r.action == "maintain":
                _need_cite(r.cite, frozen, "keeping the approval")
                if raised:
                    raise Malformed("an approval kept raises no findings")
            else:
                withdrawn_approval = True
                if not raised:
                    raise Malformed("withdrawing the approval means raising the findings it was withdrawn for")
            continue
        concern = verdict.verdict == "DISAGREE_CONCERN"
        if r.action == "maintain" or concern:
            _need_cite(r.cite, frozen, f"{r.action} of {r.id}")
        elif r.cite is not None and (problem := cite_problem(r.cite, frozen)) is not None:
            raise Malformed(f"withdraw of {r.id}: {problem}")
        if r.action == "maintain":
            maintained.append(r.id)
    approves = not maintained and not withdrawn_approval and not state.upheld
    if (turn.verdict == "approve") != approves:
        raise Malformed("approve means no finding is maintained, raised or upheld")
    for r in turn.responses:
        if r.id != APPROVAL and r.action == "withdraw":
            state.dropped.append(r.id)
    state.findings.update({f.id: f for f in turn.findings})
    state.disputed = {}
    state.approval_withdrawn = withdrawn_approval
    state.approved_by_r = approves
    state.to_audit = [*maintained, *raised] or ([APPROVAL] if approves else [])


def _critic(state: State, turn: CriticTurn, frozen: Mapping[str, Sequence[str]]) -> None:
    got = [v.id for v in turn.verdicts]
    if sorted(got) != sorted(state.to_audit):
        raise Malformed(f"the critic must judge exactly {', '.join(state.to_audit) or 'nothing'}")
    for v in turn.verdicts:
        if v.verdict == "DISAGREE_EVIDENCE":
            _need_cite(v.cite, frozen, f"the evidence against {v.id}")
        elif v.verdict != "AGREE" and not v.why.strip():
            raise Malformed(f"{v.verdict} on {v.id} needs a reason")
        if v.id == APPROVAL and v.verdict == "OUT_OF_SCOPE":
            raise Malformed("an approval is not out of scope")
    for v in turn.verdicts:
        if v.id == APPROVAL:
            state.approval_agreed = v.verdict == "AGREE"
            if not state.approval_agreed:
                state.disputed[APPROVAL] = v
        elif v.verdict == "AGREE":
            state.upheld.append(v.id)
        elif v.verdict == "OUT_OF_SCOPE":
            state.dropped.append(v.id)
        else:
            state.disputed[v.id] = v
    state.to_audit = []


@dataclass(frozen=True)
class Next:
    """What comes after the turns so far: ``run`` a role at an exchange, or an outcome."""

    kind: Literal["run", "pass", "findings", "unresolved"]
    role: str = ""
    exchange: int = 0


def decide(state: State, done: Sequence[tuple[str, int]]) -> Next:
    """The next step after the accepted turns ``done`` (role, exchange), in order, as ``state`` holds them."""
    if not done:
        return Next("run", "reviewer", 1)
    role, exchange = done[-1]
    if role == "reviewer":
        if state.to_audit:
            return Next("run", "critic", exchange)
        # all R had left it withdrew, and something was upheld
        return Next("findings")
    if not state.disputed:
        if state.upheld:
            return Next("findings")
        if state.approval_agreed:
            return Next("pass")
        if exchange < EXCHANGES:  # everything withdrawn or out of scope: R is to say it approves
            return Next("run", "reviewer", exchange + 1)
        return Next("unresolved")
    if exchange < EXCHANGES:
        return Next("run", "reviewer", exchange + 1)
    return Next("findings") if state.upheld else Next("unresolved")


def replay(turns: Sequence[Turn], frozen: Mapping[str, Sequence[str]]) -> State:
    """``state`` after ``turns``, each checked again in order (they were accepted once; a changed frozen file makes one
    Malformed)."""
    state = State()
    for turn in turns:
        apply(state, turn, frozen)
    return state
