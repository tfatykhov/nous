"""The adversarial review's rules, with no database: the envelope each role turn ends with, its check against the turns
before it and the frozen work, and what comes next.

One review is at most ``EXCHANGES`` exchanges of a reviewer turn (R) and a critic turn (C), in this order: R1, C1, R2,
C2, R3, C3. R1 lists the findings, each citing ``file:line`` with the quoted text; a later R adds none, except in answer
to a disputed approval or when sent back to finish reading. C gives one verdict per finding R put to it: AGREE
upholds it, OUT_OF_SCOPE (citing the line of
INTENT, or of a text file the owner attached, that shows it is not asked for) drops it, DISAGREE_EVIDENCE (with its
own citation) and DISAGREE_CONCERN (a reason, no citation) send it back to R, who maintains it with a citation or
withdraws it. A withdrawal after a mere concern needs a citation too: R may not give up a finding only because it was
called speculative. When R approves without notes, C gives a verdict on the approval itself.

An upheld P1 or P2 blocks the review. Upheld P3s alone pass as notes once there is no open blocker. An
approval C does not agree with goes back to R at the next exchange, who either approves again with a citation that
grounds it, or withdraws the approval and raises the findings it now sees (each cited, C judges them as R1's).
A disputed approval or severity stays unresolved at the cap. A P3 disputed only on its merits passes as a note.
A critic challenging a P3's severity asks for P1 or P2. R must raise it or withdraw it.
Every citation given is checked against the
frozen work, wherever it stands. A finding the harness raised itself (``State.forced``: a commit it found missing) is
upheld whatever R and C say: it makes FINDINGS where there would be a PASS or UNRESOLVED.

A fix check (the review after one with findings in the same cycle, ``State.scope`` set) carries the earlier blocking
findings in as ``E1``, ``E2``, … (``State.carried``). R1 answers each in its responses, with a citation: withdraw (the
change fixed it) or maintain (it is still there, and C judges it as a finding). C audits each fix R claims, by its id,
whatever R's verdict: AGREE settles it (dropped), a disagreement goes back to R, who claims it again with a citation
or maintains it, and at the cap it stays disputed, a blocker. A fix passes only once C has agreed with it. A new P1
blocks anywhere; a new P2 only in a file of ``scope`` (the files that changed, and those of the earlier findings),
else it is a note.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nous.goals.review import DuplicateKeyError, strict_loads

EXCHANGES = 3
MARKER = "REVIEW_ENVELOPE"
INTENT = "INTENT"  # the file of the owner's words: what OUT_OF_SCOPE cites
ATTACHMENTS = "ATTACHMENTS/"  # the frozen copies of the files the owner attached: owner text OUT_OF_SCOPE may cite too
APPROVAL = "approval"
FINDINGS_MAX = 20
ANSWERS_MAX = 2 * FINDINGS_MAX + 1  # R's responses, C's verdicts: a fix check's carried, new ones, approval
_ID = r"^F[1-9][0-9]?$"
_SHORT_ID = re.compile(r"[A-Za-z]{1,4}-?[0-9]{1,3}")  # an id as "N1": the only text of a role its rejection repeats
REJECTION_CHARS = 400  # of what failed in an envelope: a retry's brief shows 500 of its whole reason
_FENCE = re.compile(r"^\s*```(?:json)?\s*\n(.*)\n\s*```\s*$", re.DOTALL)
_MARKER_LINE = re.compile(rf"^[ \t]*{MARKER}[ \t]*$", re.MULTILINE)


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
    severity: Literal["P1", "P2"] | None = None  # raise a disputed P3 on maintain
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
    responses: list[Response] = Field(default_factory=list, max_length=ANSWERS_MAX)


class CriticVerdict(_Strict):
    severity: Literal["P1", "P2"] | None = None  # proposed severity on a disagreement
    id: str = Field(min_length=1, max_length=10)
    verdict: Literal["AGREE", "DISAGREE_EVIDENCE", "DISAGREE_CONCERN", "OUT_OF_SCOPE"]
    why: str = Field(default="", max_length=2000)
    cite: Citation | None = None


class CriticTurn(_Strict):
    role: Literal["critic"]
    exchange: int = Field(ge=1, le=EXCHANGES)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    verdicts: list[CriticVerdict] = Field(max_length=ANSWERS_MAX)


Turn = ReviewerTurn | CriticTurn


def envelope_schema(
    role: str,
    exchange: int,
    digest: str,
    judge: Sequence[str] = (),
    *,
    new_findings: bool = True,
    carried: Sequence[str] = (),
) -> dict[str, Any]:
    """The JSON schema of the ``review`` field of one role run's report, for strict tool use: every object closed, no
    reference, and none of the lengths and ranges it does not take, which ``parse`` checks. ``judge``: the only ids
    the critic can name (``to_judge``). ``new_findings``: whether a later review may add findings
    (``new_findings_allowed``); without, its schema has no ``findings``. ``carried``: a fix check's earlier findings
    (``State.carried``), which R1 answers."""
    text = {"type": "string"}

    def one_of(*values: str) -> dict[str, Any]:
        return {"type": "string", "enum": list(values)}

    def closed(properties: dict[str, Any], optional: Sequence[str] = ()) -> dict[str, Any]:
        required = [name for name in properties if name not in optional]
        return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}

    cite = {"file": text, "line": {"type": "integer"}, "quote": text}
    may = {"severity": one_of("P1", "P2"), "cite": closed(cite)}  # left out where they do not apply
    head = {
        "role": {"type": "string", "const": role},
        "exchange": {"type": "integer", "const": exchange},
        "digest": {"type": "string", "const": digest},
    }
    if role == "critic":
        kinds = one_of("AGREE", "DISAGREE_EVIDENCE", "DISAGREE_CONCERN", "OUT_OF_SCOPE")
        verdict = closed({"id": one_of(*judge) if judge else text, "verdict": kinds, "why": text, **may}, tuple(may))
        least = {"minItems": 1} if judge else {}
        return closed({**head, "verdicts": {"type": "array", "items": verdict, **least}})
    finding = closed(
        {"id": {"type": "string", "pattern": _ID}, "severity": one_of("P1", "P2", "P3"), **cite, "claim": text}
    )
    answered: dict[str, Any] = {"type": "string", "pattern": rf"^(F[1-9][0-9]?|{APPROVAL})$"}
    if carried:
        answered = (
            one_of(*carried) if exchange == 1 else {"type": "string", "pattern": rf"^([EF][1-9][0-9]?|{APPROVAL})$"}
        )
    response = closed({"id": answered, "action": one_of("maintain", "withdraw"), "why": text, **may}, tuple(may))
    # A later review that listed every finding again was refused (G-0031): it names only new ones, or has no field.
    said = "Every finding, P3 notes too, goes here, numbered F1, F2, …" if exchange == 1 else LATER_FINDINGS
    findings = {"findings": {"type": "array", "items": finding, "description": said}}
    return closed(
        {
            **head,
            "verdict": one_of("approve", "findings"),
            **(findings if exchange == 1 or new_findings else {}),
            "responses": {"type": "array", "items": response},
        }
    )


LATER_FINDINGS = (
    "Only findings new in this review, numbered after the highest id so far. Never list an earlier finding again: "
    "answer only the ones the critic disputed, in responses, where a raise of a severity goes too"
)


def envelope_spec(
    role: str,
    exchange: int,
    digest: str,
    *,
    notes_enabled: bool = True,
    new_findings: bool = True,
    carried: Sequence[str] = (),
) -> str:
    """What the task text tells a role its report must hold: the ``review`` field (``envelope_schema``), or, in a
    review frozen before the notes, the block its summary ends with. ``new_findings`` and ``carried`` as for
    ``envelope_schema``."""
    # A model copies the example: a severity shown unconditionally came back on every verdict (G-0031).
    when = "only to raise a P3 you maintain" if role == "reviewer" else "only on a DISAGREE_* of a P3"
    severity = f'"severity": "P1" or "P2" ({when}; otherwise leave it out), ' if notes_enabled else ""
    numbers = ""
    if role == "reviewer":
        adds = exchange == 1 or new_findings
        listed = (
            '"findings": [{"id": "F1", "severity": "P1", "file": "<path as listed>", "line": 12, "quote": "<the exact '
            'text of that line or lines>", "claim": "<what is wrong>"}], '
            if adds
            else ""
        )
        body = (
            f'{{"role": "reviewer", "exchange": {exchange}, "digest": "{digest}", "verdict": "approve" or "findings", '
            f'{listed}"responses": [{{"id": "F1", "action": '
            f'"maintain" or "withdraw", {severity}'
            '"why": "<reason>", "cite": {"file": "...", "line": 3, "quote": "..."}}]}'
        )
        if exchange == 1:
            numbers = ". Number every finding F1, F2, …" + (", P3 notes too" if notes_enabled else "")
            if carried:
                numbers += (
                    f". In responses, answer exactly the earlier findings {', '.join(carried)}, each with a cite: "
                    '"withdraw" one the change fixed, citing the line that fixes it; "maintain" one still there, '
                    "citing where"
                )
        elif adds:
            numbers = f". findings: {LATER_FINDINGS[0].lower()}{LATER_FINDINGS[1:]}"
        else:
            numbers = (
                ". This review adds no findings, so it has no findings field: answer the disputed ones in responses"
            )
    else:
        body = (
            f'{{"role": "critic", "exchange": {exchange}, "digest": "{digest}", "verdicts": [{{"id": "F1" or '
            '"approval", "verdict": "AGREE" or "DISAGREE_EVIDENCE" or "DISAGREE_CONCERN" or "OUT_OF_SCOPE", '
            f'{severity}"why": '
            '"<reason>", "cite": {"file": "...", "line": 3, "quote": "..."}}]}'
        )
    if notes_enabled:
        return (
            f"Give your envelope in the `review` field of submit_final_report, as this object{numbers}:\n{body}\n"
            "The summary says the same in two or three plain sentences, with no JSON."
        )
    return (
        f"End the summary you submit with submit_final_report with a line that says only {MARKER}, followed by one "
        f"JSON object, and nothing after it{numbers}:\n{body}"
    )


def _what_failed(error: ValueError) -> str:
    """Which field of an envelope broke which rule, for the role's next try. It also reaches the journal and the hold,
    so it repeats none of the role's text: an unknown field is not named, and an id only when it is as short as N1."""
    if isinstance(error, DuplicateKeyError):  # a JSONDecodeError that knows no position
        return "an object in it has the same field twice"
    if isinstance(error, json.JSONDecodeError):
        return f"it is not valid JSON at line {error.lineno}, column {error.colno}"
    if not isinstance(error, ValidationError):  # a number longer than Python reads
        return "it is not valid JSON"
    said: dict[str, None] = {}  # in order, each once
    for e in error.errors(include_url=False):
        unknown = e["type"] == "extra_forbidden"
        loc = e["loc"][:-1] if unknown else e["loc"]
        path = "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in loc).lstrip(".") or "it"
        if unknown:
            said[f"{path} has a field that is not allowed"] = None
        elif e["type"] == "string_pattern_mismatch" and loc[-1] == "id":
            value = f" '{e['input']}'" if _SHORT_ID.fullmatch(e["input"]) else ""
            said[f"{path}{value} must be F followed by a number (F1, F2, …)"] = None
        else:
            said[f"{path}: {e['msg']}"] = None
    problems = list(said)
    shown = len(problems)
    while shown > 1 and len("; ".join(problems[:shown])) > REJECTION_CHARS - 20:
        shown -= 1
    more = f"; and {len(problems) - shown} more" if shown < len(problems) else ""
    return "; ".join(problems[:shown])[: REJECTION_CHARS - 20] + more


def parse(text: str | None, *, role: str, exchange: int, digest: str, review: Any = None) -> Turn:
    """The envelope of a role's report: its ``review`` field, else (None) the block at the end of its summary ``text``.
    Raises Malformed."""
    where, tail = "review field", ""
    if review is None:
        marks = list(_MARKER_LINE.finditer(text or ""))
        if not marks:
            raise Malformed(f"the report has no line that says only {MARKER}")
        where, tail = f"{MARKER} block", (text or "")[marks[-1].end() :].strip()
        fenced = _FENCE.match(tail)
        if fenced:
            tail = fenced[1]
    try:
        raw = strict_loads(tail) if review is None else review
        turn: Turn = (ReviewerTurn if role == "reviewer" else CriticTurn).model_validate(raw)
    except (ValueError, ValidationError) as e:
        raise Malformed(f"the {where} is not a valid {role} envelope: {_what_failed(e)}") from None
    if turn.exchange != exchange:
        raise Malformed(f"the envelope says exchange {turn.exchange}, this is exchange {exchange}")
    if turn.digest != digest:
        raise Malformed("the envelope names another candidate")
    return turn


def _norm(text: str) -> str:
    return " ".join(text.split())


def _within(part: str, line: str, *, ends: bool = False, starts: bool = False) -> bool:
    """``part`` in ``line`` without cutting a word ("turn" is not in "return"); ``ends``: at its end, ``starts``: at
    its start."""
    word = (r"\b" if re.match(r"\w", part) else "") + re.escape(part) + (r"\b" if re.search(r"\w\Z", part) else "")
    return re.search(("^" if starts else "") + word + (r"\Z" if ends else ""), line) is not None


def cite_problem(cite: Citation, frozen: Mapping[str, Sequence[str]]) -> str | None:
    """Why ``cite`` is not true to the frozen work, or None: the file is one of it, the line is in it, and the quote's
    lines are the file's lines from that one on (spaces aside, a blank line one too): a one-line quote is within its
    line, a longer one ends its first line, holds the lines between whole and starts its last."""
    lines = frozen.get(cite.file)  # the role's file name is never said back: it can reach a hold's reason
    if lines is None:
        return "an invalid citation: its file is not one of the work under review"
    if cite.line > len(lines):
        return f"an invalid citation: its file has {len(lines)} lines, not {cite.line}"
    quoted = [_norm(part) for part in cite.quote.splitlines()]
    while quoted and not quoted[-1]:
        quoted.pop()
    while quoted and not quoted[0]:
        quoted.pop(0)
    got = [_norm(line) for line in lines[cite.line - 1 : cite.line - 1 + len(quoted)]]
    if quoted and len(got) == len(quoted):
        if len(quoted) == 1 and _within(quoted[0], got[0]):
            return None
        if (
            len(quoted) > 1
            and _within(quoted[0], got[0], ends=True)
            and _within(quoted[-1], got[-1], starts=True)
            and got[1:-1] == quoted[1:-1]
        ):
            return None
    return f"an invalid citation: the quote is not what its file says at line {cite.line}"


@dataclass
class State:
    """What the turns so far settled. ``open``: the findings C is to judge next, or R is to answer next."""

    findings: dict[str, Finding] = field(default_factory=dict)
    upheld: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)  # withdrawn by R, or out of scope by C
    forced: list[str] = field(default_factory=list)  # the harness's own findings (in ``findings``): always upheld
    disputed: dict[str, CriticVerdict] = field(default_factory=dict)  # C's verdict R is to answer
    to_audit: list[str] = field(default_factory=list)  # what C is to judge next, ``APPROVAL`` among them
    approved_by_r: bool = False
    approval_withdrawn: bool = False
    approval_agreed: bool = False
    notes_enabled: bool = True  # fixed when the candidate is frozen
    maintained: list[str] = field(default_factory=list)  # disputed findings now back with the critic
    scope: frozenset[str] | None = None  # a fix check: where a new P2 blocks; None, a full review
    carried: list[str] = field(default_factory=list)  # a fix check's earlier blocking findings (in ``findings``)
    fixed: list[str] = field(default_factory=list)  # those R claims fixed: C audits each, and AGREE drops it

    def would_block(self, f: Finding) -> bool:
        """Whether ``f``, upheld, blocks: P1 and P2 do, but in a fix check a new P2 only in a file of ``scope``."""
        if not self.notes_enabled:
            return True
        if f.severity == "P3":
            return False
        return self.scope is None or f.severity == "P1" or f.id in self.carried or f.file in self.scope

    def blocks(self, fid: str) -> bool:
        return fid in self.forced or self.would_block(self.findings[fid])

    def raises(self, fid: str, severity: str) -> bool:
        """Whether ``severity`` proposed for ``fid`` changes anything: a finding that does not block yet, made more
        severe. In a full review that is a P3 made P1 or P2."""
        return fid != APPROVAL and not self.blocks(fid) and severity < self.findings[fid].severity

    def pending_blocker(self, fid: str) -> bool:
        dispute = self.disputed.get(fid)
        return fid == APPROVAL or self.blocks(fid) or (dispute is not None and dispute.severity is not None)

    def open_notes(self) -> list[str]:
        """At the cap, a P3 can pass as a note only if its severity is uncontested."""
        return [fid for fid in (*self.disputed, *self.maintained) if not self.pending_blocker(fid)]


def _without_severity[S: _Strict](item: S) -> S:
    """``item`` as if it had been sent without a severity, so the turn stored and replayed holds none."""
    return type(item).model_validate(item.model_dump(exclude_unset=True, exclude={"severity"}))


def _need_cite(cite: Citation | None, frozen: Mapping[str, Sequence[str]], what: str) -> None:
    if cite is None:
        raise Malformed(f"{what} needs a citation")
    _check_cite(cite, frozen, what)


def _check_cite(cite: Citation | None, frozen: Mapping[str, Sequence[str]], what: str) -> None:
    """A citation given where none is needed is checked all the same: none may be made up."""
    if cite is not None and (problem := cite_problem(cite, frozen)) is not None:
        raise Malformed(f"{what}: {problem}")


def apply(state: State, turn: Turn, frozen: Mapping[str, Sequence[str]]) -> None:
    """Check ``turn`` against the turns before it (``state``) and the frozen work, then add it to ``state``. Raises
    Malformed, and then changes nothing."""
    if isinstance(turn, ReviewerTurn):
        _reviewer(state, turn, frozen)
    else:
        _critic(state, turn, frozen)


def _first_of_fix_check(
    state: State, turn: ReviewerTurn, frozen: Mapping[str, Sequence[str]]
) -> tuple[list[str], list[Response]]:
    """R1 of a fix check: each carried finding answered with a citation, withdrawn (fixed) or maintained. Returns the
    maintained ids and the responses as stored (no severity: a carried finding keeps its own)."""
    got = sorted(r.id for r in turn.responses)
    if got != sorted(state.carried):
        raise Malformed(
            f"the first review of a fix check answers exactly {', '.join(state.carried)}: withdraw each the change "
            "fixed, maintain each still there"
        )
    responses = [_without_severity(r) if r.severity is not None else r for r in turn.responses]
    for r in responses:
        _need_cite(r.cite, frozen, f"{r.action} of {r.id}")
    return [r.id for r in responses if r.action == "maintain"], responses


def _finishing_read(state: State) -> bool:
    """A provisional pass sends R back to finish reading, with no disputes to answer."""
    return state.notes_enabled and not state.disputed and outcome(state).kind == "pass"


def new_findings_allowed(state: State) -> bool:
    """Whether R's next (later) review may add findings: after a disputed approval or when finishing the read.
    ``_reviewer`` checks it, and the run's schema and brief say it."""
    return APPROVAL in state.disputed or _finishing_read(state)


def _reviewer(state: State, turn: ReviewerTurn, frozen: Mapping[str, Sequence[str]]) -> None:
    findings = turn.findings
    if turn.exchange > 1:
        # An earlier finding listed again restates it (G-0031: the schema asked for every finding): dropped here and
        # from the stored turn. A change to it goes through its response, which "must answer exactly" still asks for.
        findings = [f for f in turn.findings if f.id not in state.findings]
    new_blocker = any(state.would_block(f) for f in findings)
    if turn.exchange == 1:
        kept: list[str] = []
        if state.carried:
            kept, responses = _first_of_fix_check(state, turn, frozen)
        elif turn.responses:
            raise Malformed("the first review answers nothing")
        ids = [f.id for f in turn.findings]
        if len(set(ids)) != len(ids):
            raise Malformed("a finding id is used twice")
        if turn.verdict == "approve" and (new_blocker or kept):
            raise Malformed("approve means no P1 or P2 findings" + (" and no earlier one still there" if kept else ""))
        if turn.verdict == "findings" and not ids and not kept:
            raise Malformed("findings means at least one")
        for f in turn.findings:
            _need_cite(f, frozen, f"finding {f.id}")
        state.findings.update({f.id: f for f in turn.findings})
        state.to_audit = [*kept, *ids] if kept or ids else [APPROVAL]
        if state.carried:
            turn.responses = responses
            state.fixed = [fid for fid in state.carried if fid not in kept]
            state.to_audit = [*state.fixed, *state.to_audit]  # C audits each fix R claims, whatever R's verdict
        state.approved_by_r = turn.verdict == "approve"
        return
    finishing_read = _finishing_read(state)
    raised = [f.id for f in findings]
    if finishing_read and turn.verdict == "findings" and not raised:
        raise Malformed("findings means at least one new finding when finishing the read")
    if raised:
        if not new_findings_allowed(state):
            raise Malformed("a later review may add findings only after a disputed approval or when finishing the read")
        if len(set(raised)) != len(raised):
            raise Malformed("a finding id is used twice")
        for f in findings:
            _need_cite(f, frozen, f"finding {f.id}")
    owed = list(state.disputed)
    got = [r.id for r in turn.responses]
    if sorted(got) != sorted(owed):
        raise Malformed(f"the review must answer exactly {', '.join(owed) or 'nothing'}")
    maintained: list[str] = []
    refixed: list[str] = []  # disputed fixes R claims again: C audits them again
    upgrades: dict[str, Finding] = {}
    withdrawn_approval = False
    # A severity that can raise nothing (on the approval, a finding that already blocks, or a withdraw) is dropped.
    responses = [
        _without_severity(r)
        if r.severity is not None and (not state.raises(r.id, r.severity) or r.action != "maintain")
        else r
        for r in turn.responses
    ]
    for r in responses:
        verdict = state.disputed[r.id]
        if r.severity is not None:
            upgrades[r.id] = state.findings[r.id].model_copy(update={"severity": r.severity})
        elif verdict.severity and r.action == "maintain":
            raise Malformed(f"raise or withdraw {r.id}: the critic disputed its severity")
        if r.id == APPROVAL:
            if r.action == "maintain":
                _need_cite(r.cite, frozen, "keeping the approval")
                if raised:
                    raise Malformed("an approval kept raises no findings")
            else:
                _check_cite(r.cite, frozen, "withdrawing the approval")
                withdrawn_approval = True
                if not raised:
                    raise Malformed("withdrawing the approval means raising the findings it was withdrawn for")
            continue
        concern = verdict.verdict == "DISAGREE_CONCERN"
        claimed = r.id in state.fixed  # a fix C disputed: withdraw claims it again, maintain says it is still there
        if r.action == "maintain" or concern or claimed:
            _need_cite(r.cite, frozen, f"{r.action} of {r.id}")
        else:
            _check_cite(r.cite, frozen, f"withdraw of {r.id}")
        if r.action == "maintain":
            maintained.append(r.id)
        elif claimed:
            refixed.append(r.id)
    approves = turn.verdict == "approve"
    if approves and (new_blocker or upgrades or any(state.blocks(fid) for fid in maintained + state.upheld)):
        raise Malformed("approve means no P1 or P2 is maintained, raised or upheld")
    if not approves and not (maintained or raised or state.upheld):
        raise Malformed("findings means at least one maintained, raised or upheld finding")
    turn.responses = responses
    turn.findings = findings
    for r in turn.responses:
        if r.id != APPROVAL and r.action == "withdraw" and r.id not in state.fixed:
            state.dropped.append(r.id)
    state.fixed = [fid for fid in state.fixed if fid not in maintained]
    state.findings.update({f.id: f for f in turn.findings})
    state.findings.update(upgrades)
    state.maintained = maintained
    state.disputed = {}
    if raised or not approves:  # C agreed with an approval R no longer gives: R approves again, and C audits that
        state.approval_agreed = False
    state.approval_withdrawn = withdrawn_approval
    state.approved_by_r = approves
    state.to_audit = [*refixed, *maintained, *raised]
    if refixed and approves and not state.approval_agreed:
        state.to_audit.append(APPROVAL)  # an approval kept beside a fix claimed again: C audits both at once
    # A critic who upheld a note may have read only the cited lines. Audit the final approval too.
    if not finishing_read and not state.to_audit and not any(state.blocks(fid) for fid in state.upheld):
        state.to_audit = [APPROVAL]


def to_judge(state: State) -> list[str]:
    """The ids C must judge now, each once and no other: its brief names them and ``_critic`` checks them."""
    if not state.to_audit and state.notes_enabled and outcome(state).kind == "pass":
        return [APPROVAL]  # completing missing reading after an otherwise settled review
    return state.to_audit


def _critic(state: State, turn: CriticTurn, frozen: Mapping[str, Sequence[str]]) -> None:
    got = [v.id for v in turn.verdicts]
    expected = to_judge(state)
    if sorted(got) != sorted(expected):
        twice = "".join(f"; {fid} is judged twice" for fid in expected if got.count(fid) > 1)
        raise Malformed(f"the critic must judge exactly {', '.join(expected) or 'nothing'}{twice}")
    # Only a disagreement on a P3 can propose a higher severity; any other (on the approval, a finding that already
    # blocks, or an AGREE or OUT_OF_SCOPE) means nothing and is dropped. AGREE keeps the finding as R wrote it.
    verdicts = [
        _without_severity(v)
        if v.severity and (not state.raises(v.id, v.severity) or not v.verdict.startswith("DISAGREE_"))
        else v
        for v in turn.verdicts
    ]
    for v in verdicts:
        if v.id == APPROVAL and v.verdict == "OUT_OF_SCOPE":
            raise Malformed("an approval is not out of scope")
        if v.verdict != "AGREE" and not v.why.strip():
            raise Malformed(f"{v.verdict} on {v.id} needs a reason")
        if v.verdict == "DISAGREE_EVIDENCE":
            _need_cite(v.cite, frozen, f"the evidence against {v.id}")
        elif v.verdict == "OUT_OF_SCOPE":
            _need_cite(v.cite, frozen, f"OUT_OF_SCOPE on {v.id}")
            if v.cite is not None and v.cite.file != INTENT and not v.cite.file.startswith(ATTACHMENTS):
                raise Malformed(
                    f"OUT_OF_SCOPE on {v.id} cites {INTENT} or a file under {ATTACHMENTS}, the owner's words, not "
                    "another file"
                )
        elif v.verdict == "DISAGREE_CONCERN" and v.cite is not None:
            raise Malformed(f"DISAGREE_CONCERN on {v.id} has no citation: with one, it is DISAGREE_EVIDENCE")
        else:
            _check_cite(v.cite, frozen, f"{v.verdict} on {v.id}")
    turn.verdicts = verdicts
    for v in turn.verdicts:
        if v.id == APPROVAL:
            state.approval_agreed = v.verdict == "AGREE"
            if not state.approval_agreed:
                state.disputed[APPROVAL] = v
        elif v.verdict == "AGREE" and v.id in state.fixed:
            state.dropped.append(v.id)  # C agrees the change fixed it
        elif v.verdict == "AGREE":
            state.upheld.append(v.id)
        elif v.verdict == "OUT_OF_SCOPE":
            state.dropped.append(v.id)
        else:
            state.disputed[v.id] = v
    state.to_audit = []
    state.maintained = []


@dataclass(frozen=True)
class Next:
    """What comes after the turns so far: ``run`` a role at an exchange, or an outcome."""

    kind: Literal["run", "pass", "findings", "unresolved"]
    role: str = ""
    exchange: int = 0


def outcome(state: State) -> Next:
    """An agreed note can pass, but cannot settle an outstanding P1, P2 or disputed approval."""
    if state.forced or any(state.blocks(fid) for fid in state.upheld):
        return Next("findings")
    if any(state.pending_blocker(fid) for fid in (*state.disputed, *state.to_audit)):
        return Next("unresolved")
    if any(fid not in state.dropped for fid in state.fixed):
        return Next("unresolved")  # a fix R claims never passes before C AGREEs with it
    return Next("pass" if state.upheld or state.approval_agreed or state.open_notes() else "unresolved")


def decide(state: State, done: Sequence[tuple[str, int]]) -> Next:
    """The next step after the accepted turns ``done`` (role, exchange), in order, as ``state`` holds them."""
    if not done:
        return Next("run", "reviewer", 1)
    role, exchange = done[-1]
    if role == "reviewer":
        return Next("run", "critic", exchange) if state.to_audit else outcome(state)
    if exchange < EXCHANGES and (state.disputed or not (state.upheld or state.forced or state.approval_agreed)):
        # Answer a dispute or explicitly approve after all findings were dropped.
        return Next("run", "reviewer", exchange + 1)
    return outcome(state)


def replay(
    turns: Sequence[Turn],
    frozen: Mapping[str, Sequence[str]],
    forced: Sequence[Finding] = (),
    *,
    notes_enabled: bool = True,
    carried: Sequence[Finding] = (),
    scope: frozenset[str] | None = None,
) -> State:
    """``state`` after ``turns``, each checked again in order (they were accepted once; a changed frozen file makes one
    Malformed). ``forced``: the harness's own findings, upheld from the start (ids not of R's ``F<n>`` form).
    ``carried`` and ``scope``: a fix check's earlier blocking findings (``E<n>``, never checked against this work)
    and the files where a new P2 blocks."""
    state = State(
        findings={f.id: f for f in (*forced, *carried)},
        forced=[f.id for f in forced],
        notes_enabled=notes_enabled,
        scope=scope,
        carried=[f.id for f in carried],
    )
    for turn in turns:
        apply(state, turn, frozen)
    return state
